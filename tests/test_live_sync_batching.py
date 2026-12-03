"""Live sync write batches, controlled stops, progress (`running`), contention and crash recovery (mock ChatGPT only).

Synthetic fixtures only. Mid-run assertions read through another thread's connection, never the writer's.
"""

from __future__ import annotations

import copy
import json
import math
import threading
import time

import pytest
from chatgpt_fakes import TOKEN, WALL, FakeChatGPT, FakeClock, env_with
from fixtures.make_fixture_export import (
    PROJECT_IDS,
    fixture_conversations,
    make_fixture_export,
)
from organizer import services
from organizer.config import load_settings
from organizer.discovery import chatgpt_sync
from organizer.discovery.chatgpt_sync import (
    _iso,
    _Stored,
    _update_state,
    select_details,
)
from organizer.discovery.snapshots import membership_in_snapshot, snapshot_rows
from organizer.discovery.sync import run_sync
from organizer.integrations import export_importer
from organizer.integrations.chatgpt_reader import Listed
from organizer.integrations.export_importer import INTERRUPTED_IMPORT, import_export
from organizer.storage.db import utcnow
from pydantic import ValidationError
from test_service_chatgpt_sync import (
    JSON_CT,
    _plan_item,
    _status,
    dump_db,
    no_canary,
    project_members,
)

FIN, PRT, HOME = (PROJECT_IDS[k] for k in ("finance", "printing", "home"))


@pytest.fixture
def live(settings):
    settings.live_sync.enabled = True
    return settings


def kw(fake: FakeChatGPT, *, wall=lambda: WALL, clock: FakeClock | None = None) -> dict:
    clock = clock or FakeClock()
    return {"transport": fake.transport(), "env": env_with(), "clock": clock, "sleep": clock.sleep, "wall": wall}


def run(db, settings, fake, **extra):
    return chatgpt_sync.run_live_sync(db, settings, actor="test", **kw(fake), **extra)


def read_other(fn):
    """Run `fn` on another thread (its own connection): sees committed rows only."""
    box: dict = {}
    t = threading.Thread(target=lambda: box.setdefault("v", fn()))
    t.start()
    t.join(10)
    return box["v"]


def detail_requests(fake: FakeChatGPT) -> int:
    return fake.count("get_conversation")


def _newest_first(fake: FakeChatGPT) -> list[str]:
    """Versioned conversations in the order a first run fetches them."""
    return sorted((c for c, v in fake.convs.items() if v.get("update_time")),
                  key=lambda c: (-fake.convs[c]["update_time"], c))


def synthetic(n: int) -> dict[str, dict]:
    base = next(c for c in fixture_conversations() if c.get("update_time") and not c.get("is_archived")
                and c.get("conversation_template_id") is None and "conversation_template_id" in c)
    out = {}
    for i in range(n):
        c = copy.deepcopy(base)
        cid = f"synthetic-{i:04d}"
        c.update(conversation_id=cid, id=cid, title=f"Synthetic chat {i}", update_time=base["update_time"] + 60 * i)
        out[cid] = c
    return out


# --------------------------------------------------------------------------- batches


def test_batches_commit_while_the_run_continues(db, live):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()
    mid: dict = {}

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) == 13 and not mid:
            mid.update(read_other(lambda: {
                "convs": db.scalar("SELECT COUNT(*) FROM conversations"),
                "imports": [dict(r) for r in db.query("SELECT id, status, source_sha256 FROM imports")],
                "snapshots": db.scalar("SELECT COUNT(*) FROM snapshots"),
                "status": chatgpt_sync.live_sync_status(db, live, env=env_with(), now=WALL),
                "dump": dump_db(db)}))

    fake.on_request = hook
    res = run(db, live, fake)
    assert mid["convs"] == 10 and mid["snapshots"] == 0
    assert len(mid["imports"]) == 1 and mid["imports"][0]["status"] == "running"
    assert mid["imports"][0]["source_sha256"].startswith("live:")
    running = mid["status"]["running"]
    assert running["stage"] == "fetch" and running["details_total"] == 38 and running["details_fetched"] == 12
    assert running["conversations_imported"] == 10 and running["batches_committed"] == 2
    assert running["import_id"] == mid["imports"][0]["id"] and running["conversations_seen"] == 38
    assert running["job_id"] is None and running["job_kind"] is None and running["requests"] > 0
    assert set(running) == set(chatgpt_sync.PROGRESS_FIELDS) and no_canary(mid["dump"])
    s = res["summary"]
    assert s["status"] == "succeeded" and s["conversations_imported"] == s["details_fetched"] == 38
    assert s["import_id"] == mid["imports"][0]["id"]
    assert db.scalar("SELECT COUNT(*) FROM imports") == 1 and db.scalar("SELECT COUNT(*) FROM snapshots") == 1
    assert res["import"]["stats"]["write_batches"] == math.ceil(38 / 5)
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action = 'import.completed'") == 1
    assert len(snapshot_rows(db, s["snapshot_id"])) == 38
    assert "current_run" not in chatgpt_sync.load_state(db)
    assert chatgpt_sync.live_sync_status(db, live, env=env_with(), now=WALL)["running"] is None


def test_default_batch_publishes_first_at_50(db, live):
    assert live.live_sync.batch_size == 50
    fake = FakeChatGPT(convs=synthetic(60), names={})
    counts: dict = {}

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) in (50, 51):
            counts[detail_requests(fake)] = read_other(lambda: db.scalar("SELECT COUNT(*) FROM conversations"))

    fake.on_request = hook
    res = run(db, live, fake)
    assert counts == {50: 0, 51: 50}
    assert res["summary"]["conversations_imported"] == 60 and res["import"]["stats"]["write_batches"] == 2
    order = [r.url.path.rsplit("/", 1)[1] for r in fake.requests if "/conversation/" in r.url.path]
    assert order[:2] == ["synthetic-0059", "synthetic-0058"]  # newest first


def test_staged_bytes_flush_early_and_never_stop_the_run(db, live):
    fake = FakeChatGPT()
    sizes = [len(json.dumps(c).encode()) for c in fake.convs.values()]
    live.live_sync.max_staged_bytes = 2 * max(sizes) + 10
    res = run(db, live, fake)
    s = res["summary"]
    assert sum(sizes) > live.live_sync.max_staged_bytes  # the run's total exceeds one batch's limit
    assert s["status"] == "succeeded" and s["conversations_imported"] == 38
    assert 1 < res["import"]["stats"]["write_batches"] < 38


def test_an_oversize_detail_is_skipped_and_deferred(db, live):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()
    limit = 2 * max(len(json.dumps(c).encode()) for c in fake.convs.values()) + 10
    live.live_sync.max_staged_bytes = limit
    big = _newest_first(fake)[3]
    fake.detail_override[big] = (200, JSON_CT, b" " * (limit + 1))
    res = run(db, live, fake)
    s = res["summary"]
    assert s["status"] == "partial" and s["issue"]["code"] == "coverage_unverified" and s["snapshot_id"]
    assert s["conversations_imported"] == s["details_fetched"] == 37 and s["requests"] == len(fake.requests)
    assert any("over the response size limit" in w for w in res["import"]["warnings"])
    assert not any("budget" in w for w in res["import"]["warnings"])
    assert set(chatgpt_sync.load_state(db)["deferred"]["conversations"]) == {big}
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE id = ?", (big,)) == 0
    changed = _newest_first(fake)[-1]
    fake.convs[changed]["update_time"] += 100_000  # a change ordered before it: a later run gets past it
    fake.requests.clear()
    s = run(db, live, fake)["summary"]
    fetched = [r.url.path.rsplit("/", 1)[1] for r in fake.requests if "/conversation/" in r.url.path]
    assert fetched[0] == changed and fetched[-1] == big and s["conversations_imported"] >= 1
    del fake.detail_override[big]
    s = run(db, live, fake)["summary"]
    assert s["status"] == "succeeded" and db.scalar("SELECT COUNT(*) FROM conversations WHERE id = ?", (big,)) == 1
    assert chatgpt_sync.load_state(db)["deferred"]["conversations"] == {}


# --------------------------------------------------------------------------- controlled stops

STOPS = {
    "429": ((429, {}, b"{}"), "rate_limited"),
    "401": ((401, JSON_CT, b"{}"), "token_expired"),
    "cloudflare": ((403, {"cf-mitigated": "challenge"}, b""), "blocked_cloudflare"),
    "systematic": ((403, JSON_CT, b'{"detail": "forbidden"}'), "permission_denied"),
    "budget": (None, "budget_exhausted"),
}


@pytest.mark.parametrize("at", [1, 3, 8], ids=["before_first_detail", "within_first_batch", "after_batch_and_tail"])
@pytest.mark.parametrize("kind", list(STOPS))
def test_controlled_stops_keep_what_was_read(db, live, kind, at):
    live.live_sync.batch_size = 5
    response, code = STOPS[kind]
    fake = FakeChatGPT()
    clock = FakeClock()

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) == at:
            if response is None:
                clock.now += 10_000  # past the fetch deadline
            else:
                fake.statuses["get_conversation"] = response

    fake.on_request = hook
    res = chatgpt_sync.run_live_sync(db, live, actor="test", **kw(fake, clock=clock))
    s = res["summary"]
    read = at - 1
    assert s["conversations_seen"] == 38 and s["requests"] == len(fake.requests)
    assert s["details_fetched"] == s["conversations_imported"] == read
    assert s["issue"]["code"] == code
    if read == 0 and kind != "budget":
        assert s["status"] == "failed" and s["import_id"] is None and s["snapshot_id"] is None
        assert db.scalar("SELECT COUNT(*) FROM imports") == 0 and db.scalar("SELECT COUNT(*) FROM snapshots") == 0
    else:
        assert s["status"] == "partial" and s["import_id"] and s["snapshot_id"] and res["landed"]
        assert db.scalar("SELECT status FROM imports WHERE id = ?", (s["import_id"],)) == "succeeded"
        assert db.scalar("SELECT COUNT(*) FROM imports") == 1 and db.scalar("SELECT COUNT(*) FROM snapshots") == 1
        assert res["import"]["stats"]["write_batches"] == max(1, math.ceil(read / 5))
        assert len(snapshot_rows(db, s["snapshot_id"])) == read
    assert db.scalar("SELECT COUNT(*) FROM conversations") == read
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE missing_in_source = 1") == 0
    state = chatgpt_sync.load_state(db)
    assert "current_run" not in state and state["last_run"] == s
    assert bool(state.get("paused")) is (kind in ("401", "cloudflare", "systematic"))
    assert state.get("retry_at") == (_iso(WALL + 900) if kind == "429" else None)
    if kind == "systematic":
        assert detail_requests(fake) == read + 5


def test_partial_stop_keeps_prior_evidence_and_verifies_fresh_facts_only(db, live, tmp_path):
    import_export(db, make_fixture_export(tmp_path / "export.zip"), actor="test")
    live.live_sync.batch_size = 3
    fake = FakeChatGPT()
    before = {r["id"]: r["last_seen_at"] for r in db.query("SELECT id, last_seen_at FROM conversations")}
    moved = project_members(fake, FIN)[0]
    fake.move(moved, PRT)  # membership only: not refetched, applied with the first batch
    hidden = next(c for c, v in fake.convs.items() if v.get("conversation_template_id") is None
                  and "conversation_template_id" in v and not v["is_archived"] and v.get("update_time"))
    fake.hide_from_main = {hidden}
    versioned = sorted((c for c, v in fake.convs.items() if v.get("update_time") and c not in (moved, hidden)),
                       key=lambda c: -fake.convs[c]["update_time"])
    conflicted, fresh, echo = versioned[0], next(c for c in versioned[1:] if fake.project_of(c)), versioned[2]
    if echo == fresh:
        echo = versioned[3]
    for i, cid in enumerate(versioned[:10]):
        fake.convs[cid]["update_time"] += 10_000 - i  # changed: refetched newest first in this order
    fake.convs[conflicted]["update_time"] += 50_000
    fake.listing_project[conflicted] = PRT
    fake.convs[conflicted]["conversation_template_id"] = HOME  # listings say PRT, the detail says HOME
    fake.convs[fresh]["update_time"] += 40_000
    fake.move(fresh, HOME)
    fake.convs[echo]["update_time"] += 30_000
    body = dict(fake.convs[echo], note=f"my token is {TOKEN}")
    fake.detail_override[echo] = (200, JSON_CT, json.dumps(body).encode())
    items = {"moved": _plan_item(db, moved, PRT), "conflicted": _plan_item(db, conflicted, PRT),
             "fresh": _plan_item(db, fresh, HOME), "echo": _plan_item(db, echo, fake.project_of(echo))}
    mid: dict = {}

    def hook(op, _req):
        n = detail_requests(fake)
        if op == "get_conversation" and n == 5 and not mid:
            mid.update(read_other(lambda: {
                "moved": db.scalar("SELECT current_project_id FROM conversations WHERE id = ?", (moved,)),
                "audit": db.scalar("SELECT COUNT(*) FROM audit_log WHERE action = "
                                   "'conversation.membership_changed_in_source' AND entity_id = ?", (moved,)),
                "snapshots": db.scalar("SELECT COUNT(*) FROM snapshots")}))
        if op == "get_conversation" and n == 9:
            fake.statuses["get_conversation"] = (429, {}, b"{}")

    fake.on_request = hook
    res = run(db, live, fake)
    s = res["summary"]
    assert mid == {"moved": PRT, "audit": 1, "snapshots": 1}  # visible after the first batch, no new snapshot yet
    assert s["status"] == "partial" and s["issue"]["code"] == "rate_limited" and s["snapshot_id"]
    assert s["details_fetched"] == s["conversations_imported"] == 7  # 8 read, one skipped for the credential
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action = 'conversation.membership_changed_in_source' "
                     "AND entity_id = ?", (moved,)) == 1
    rows = snapshot_rows(db, s["snapshot_id"])
    assert len(rows) == db.scalar("SELECT COUNT(*) FROM conversations") and rows[hidden].observed is False
    assert rows[echo].observed is False and rows[conflicted].observed is False
    assert db.scalar("SELECT last_seen_at FROM conversations WHERE id = ?", (hidden,)) == before[hidden]
    assert membership_in_snapshot(db, s["snapshot_id"], hidden)[0] is True
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE missing_in_source = 1") == 0
    assert _status(db, items["moved"]) == "verified" and _status(db, items["fresh"]) == "verified"
    assert _status(db, items["conflicted"]) == "marked_applied" and _status(db, items["echo"]) == "marked_applied"
    assert no_canary(dump_db(db))


def test_listing_page_counts_survive_a_hard_listing_error(db, live):
    live.live_sync.page_size = 10
    fake = FakeChatGPT()

    def hook(op, _req):
        if op == "list_conversations" and fake.count(op) == 2:
            fake.statuses[op] = (401, JSON_CT, b"{}")

    fake.on_request = hook
    s = run(db, live, fake)["summary"]
    assert s["status"] == "failed" and s["issue"]["code"] == "token_expired"
    assert s["conversations_seen"] == 10 and s["requests"] == 2 and s["import_id"] is None
    assert s["details_fetched"] == s["conversations_imported"] == 0


def test_deferred_ids_across_several_batches(db, live):
    live.live_sync.batch_size = 3
    fake = FakeChatGPT()
    bad = sorted(fake.convs)[7]
    fake.detail_override[bad] = (403, JSON_CT, b'{"detail": "forbidden"}')
    s = run(db, live, fake)["summary"]
    assert s["status"] == "partial" and s["conversations_imported"] == 37
    assert set(chatgpt_sync.load_state(db)["deferred"]["conversations"]) == {bad}
    fake.requests.clear()
    run(db, live, fake)
    fetched = [r.url.path.rsplit("/", 1)[1] for r in fake.requests if "/conversation/" in r.url.path]
    assert fetched[-1] == bad and len(fetched) > 1


def test_import_lock_held_elsewhere_means_busy_without_detail_requests(db, live):
    held, release = threading.Event(), threading.Event()

    def holder():
        with export_importer.import_lock(db):
            held.set()
            release.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(10)
    try:
        fake = FakeChatGPT()
        s = run(db, live, fake)["summary"]
    finally:
        release.set()
        t.join(10)
    assert s["status"] == "busy" and s["issue"]["code"] == "busy" and s["import_id"] is None
    assert detail_requests(fake) == 0 and s["conversations_seen"] == 38
    assert db.scalar("SELECT COUNT(*) FROM imports") == 0 and "current_run" not in chatgpt_sync.load_state(db)


def test_short_rate_limit_is_retried_inline_without_a_cooldown(db, live):
    fake = FakeChatGPT()
    served = {"n": 0}

    def hook(op, _req):
        if op == "get_conversation":
            served["n"] += 1
            if served["n"] == 4:
                fake.statuses[op] = (429, {"retry-after": "5"}, b"{}")
            else:
                fake.statuses.pop(op, None)

    fake.on_request = hook
    s = run(db, live, fake)["summary"]
    assert s["status"] == "succeeded" and s["conversations_imported"] == 38
    assert detail_requests(fake) == 39 and s["requests"] == len(fake.requests)
    assert "retry_at" not in chatgpt_sync.load_state(db)


def test_repeated_rate_limit_stops_with_a_15_minute_cooldown(db, live):
    fake = FakeChatGPT(statuses={"get_conversation": (429, {"retry-after": "5"}, b"{}")})
    s = run(db, live, fake)["summary"]
    assert s["status"] == "failed" and s["issue"]["code"] == "rate_limited" and detail_requests(fake) == 3
    assert chatgpt_sync.load_state(db)["retry_at"] == _iso(WALL + 900)
    assert run(db, live, FakeChatGPT(), unattended=True)["skipped"] == "rate_limited"


def test_a_stored_cooldown_is_never_shortened(db):
    chatgpt_sync.record_run(db, chatgpt_sync.summary(utcnow(), "failed"), actor="t", retry_at=WALL + 5000)
    chatgpt_sync.record_run(db, chatgpt_sync.summary(utcnow(), "failed"), actor="t", retry_at=WALL + 900)
    assert chatgpt_sync.load_state(db)["retry_at"] == _iso(WALL + 5000)


# --------------------------------------------------------------------------- local failures and crashes


def test_local_batch_failure_after_a_commit(db, live, monkeypatch):
    live.live_sync.batch_size = 3
    real = export_importer._write_provider_detail
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 4:
            raise RuntimeError("disk on fire with a title in it")
        return real(*a, **k)

    monkeypatch.setattr(export_importer, "_write_provider_detail", flaky)
    res = run(db, live, FakeChatGPT())
    s = res["summary"]
    assert s["status"] == "failed" and s["issue"]["code"] == "import_failed" and not res["landed"]
    assert s["import_id"] and s["snapshot_id"] is None and s["conversations_imported"] == 3
    row = db.one("SELECT status, error FROM imports WHERE id = ?", (s["import_id"],))
    assert row["status"] == "failed" and row["error"] == "RuntimeError: import failed"
    assert db.scalar("SELECT COUNT(*) FROM conversations") == 3 and db.scalar("SELECT COUNT(*) FROM snapshots") == 0
    assert res["verification"] is None and "current_run" not in chatgpt_sync.load_state(db)
    assert "fire" not in dump_db(db)


def test_local_finalize_failure_keeps_committed_batches(db, live, monkeypatch):
    live.live_sync.batch_size = 10

    def boom(*_a, **_k):
        raise RuntimeError("snapshot exploded")

    monkeypatch.setattr(export_importer, "create_snapshot", boom)
    res = run(db, live, FakeChatGPT())
    s = res["summary"]
    assert s["status"] == "failed" and s["issue"]["code"] == "import_failed"
    assert s["import_id"] and s["snapshot_id"] is None and s["conversations_imported"] == 38
    assert db.scalar("SELECT status FROM imports WHERE id = ?", (s["import_id"],)) == "failed"
    assert db.scalar("SELECT COUNT(*) FROM snapshots") == 0 and db.scalar("SELECT COUNT(*) FROM conversations") == 38


class _Abort(BaseException):
    """An abrupt stop outside normal failure handling (like the process dying)."""


def test_abrupt_interruption_after_a_commit_is_recovered(db, live):
    live.live_sync.batch_size = 3
    fake = FakeChatGPT()

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) == 5:
            raise _Abort()

    fake.on_request = hook
    with pytest.raises(_Abort):
        run(db, live, fake)
    row = db.one("SELECT id, status FROM imports")
    assert row["status"] == "running" and db.scalar("SELECT COUNT(*) FROM conversations") == 3
    assert db.scalar("SELECT COUNT(*) FROM snapshots") == 0
    assert chatgpt_sync.live_sync_status(db, live, env=env_with(), now=WALL)["running"] is not None
    assert chatgpt_sync.live_sync_status(db, live, env=env_with(), now=WALL + 500)["running"] is None
    fake.on_request = None
    fake.requests.clear()
    s = run(db, live, fake)["summary"]
    assert s["status"] == "succeeded" and detail_requests(fake) == 38 - 3  # committed comparable bodies skipped
    old = db.one("SELECT status, error FROM imports WHERE id = ?", (row["id"],))
    assert old["status"] == "failed" and old["error"] == INTERRUPTED_IMPORT
    assert "current_run" not in chatgpt_sync.load_state(db)


# --------------------------------------------------------------------------- progress: status, jobs, CLI


def _marker(**over):
    m = {"run_id": "live_x", "job_id": None, "job_kind": None, "started_at": "2026-12-03T10:00:00Z",
         "updated_at": _iso(WALL), "stage": "fetch", "conversations_seen": 4, "details_total": 0,
         "details_fetched": 0, "conversations_imported": 0, "batches_committed": 0, "requests": 3, "import_id": None}
    m.update(over)
    return m


def _set_marker(db, marker):
    def change(state):
        state["current_run"] = marker

    _update_state(db, change)


def test_running_status_heartbeat_and_job_rules(db, live):
    _set_marker(db, _marker())
    st = chatgpt_sync.live_sync_status(db, live, env=env_with(), now=WALL + 30)
    assert st["running"]["details_total"] == 0 and st["running"]["stage"] == "fetch"  # a known empty queue
    assert chatgpt_sync.live_sync_status(db, live, env=env_with(), now=WALL + 121)["running"] is None
    _set_marker(db, _marker(updated_at="not a time"))
    assert chatgpt_sync.live_sync_status(db, live, env=env_with(), now=WALL)["running"] is None
    with db.tx() as c:
        c.execute("INSERT INTO jobs (id, kind, status, progress, created_at) VALUES ('job_1', 'sync', 'running', 0, ?)",
                  (utcnow(),))
    _set_marker(db, _marker(job_id="job_1", job_kind="sync", details_total=None, stage="list"))
    running = chatgpt_sync.live_sync_status(db, live, env=env_with(), now=WALL)["running"]
    assert running["job_id"] == "job_1" and running["job_kind"] == "sync" and running["details_total"] is None
    with db.tx() as c:
        c.execute("UPDATE jobs SET status = 'succeeded' WHERE id = 'job_1'")
    assert chatgpt_sync.live_sync_status(db, live, env=env_with(), now=WALL)["running"] is None


def test_terminal_writes_clear_only_their_own_marker(db):
    previous = chatgpt_sync.summary(utcnow(), "succeeded")
    chatgpt_sync.record_run(db, previous, actor="t")
    _set_marker(db, _marker(updated_at=_iso(time.time())))
    busy = chatgpt_sync.summary(utcnow(), "busy", issue={"code": "busy", "operation": None, "http_status": None})
    chatgpt_sync.record_run(db, busy, actor="t", contender=True)
    state = chatgpt_sync.load_state(db)
    assert state["last_run"] == previous and state["current_run"]["run_id"] == "live_x"
    chatgpt_sync.record_run(db, busy, actor="t", run_id="live_other")
    assert chatgpt_sync.load_state(db)["current_run"]["run_id"] == "live_x"
    done = chatgpt_sync.summary(utcnow(), "succeeded")
    chatgpt_sync.record_run(db, done, actor="t", run_id="live_x")
    state = chatgpt_sync.load_state(db)
    assert "current_run" not in state and state["last_run"] == done


def test_late_pipeline_failure_never_replaces_a_newer_summary(db):
    old = {**chatgpt_sync.summary(utcnow(), "succeeded"), "import_id": "imp_old"}
    new = {**chatgpt_sync.summary(utcnow(), "succeeded"), "import_id": "imp_new"}
    chatgpt_sync.record_run(db, old, actor="t")
    chatgpt_sync.record_run(db, new, actor="t")
    chatgpt_sync.mark_pipeline_failed(db, old, actor="t")
    assert chatgpt_sync.load_state(db)["last_run"]["import_id"] == "imp_new"
    stopped = {**new, "status": "partial", "issue": {"code": "rate_limited", "operation": "get_conversation",
                                                     "http_status": 429}}
    chatgpt_sync.record_run(db, stopped, actor="t")
    out = chatgpt_sync.mark_pipeline_failed(db, stopped, actor="t")
    assert out["issue"]["code"] == "rate_limited" and out["conversations_imported"] == 0  # the primary stop stays


def test_job_stages_messages_and_fractions(db, live):
    live.live_sync.batch_size = 10
    fake = FakeChatGPT()
    stages: list[str] = []
    seen: list[tuple[float, str]] = []
    out = chatgpt_sync.run_live_ingest(db, live, actor="test", progress=lambda f, m: seen.append((f, m)),
                                       on_stage=stages.append, **kw(fake))
    assert out["live_sync"]["status"] == "succeeded" and out["live_sync"]["conversations_imported"] == 38
    assert stages[:4] == ["list", "fetch", "import", "verify"] and "analyze" in stages[4:]
    fractions = [f for f, _ in seen]
    assert fractions == sorted(fractions) and fractions[-1] == 1.0
    live_part = [(f, m) for f, m in seen if "details fetched" in m]
    assert live_part and all(f <= 0.65 for f, _ in live_part)
    assert any("38 of 38 details fetched; 38 imported" in m for _, m in seen)
    assert no_canary(json.dumps(seen))


def test_scheduled_sync_reports_its_job_in_running(db, live, monkeypatch):
    from organizer import pipeline

    monkeypatch.setattr(pipeline, "run_pipeline", lambda *a, **k: {"stages": {}})
    with db.tx() as c:
        c.execute("INSERT INTO jobs (id, kind, status, progress, created_at) VALUES ('job_s', 'sync', 'running', 0, ?)",
                  (utcnow(),))
    fake = FakeChatGPT()
    seen: dict = {}

    def hook(op, _req):
        if op == "get_conversation" and not seen:
            seen.update(services.get_status(db, live)["live_sync"]["running"] or {})

    fake.on_request = hook
    stages: list[str] = []
    progress: list[float] = []
    out = run_sync(db, live, actor="scheduler", min_file_age=0, job_id="job_s", job_kind="sync",
                   on_stage=stages.append, progress=lambda f, _m: progress.append(f),
                   live_kwargs=kw(fake, wall=time.time))
    assert out["live_sync"]["status"] == "succeeded"
    assert seen["job_id"] == "job_s" and seen["job_kind"] == "sync" and seen["stage"] == "fetch"
    assert stages[:4] == ["list", "fetch", "import", "verify"]
    assert progress == sorted(progress) and max(f for f in progress if f < 1.0) <= 0.70 + 1e-9


def test_api_sync_job_carries_stage_and_running_metadata(settings, monkeypatch):
    import functools

    from fastapi.testclient import TestClient
    from organizer.api.app import create_app

    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", env_with()["ORGANIZER_CHATGPT_ACCESS_TOKEN"])
    settings.live_sync.enabled = True
    fake = FakeChatGPT()
    clock = FakeClock()
    real = chatgpt_sync.run_live_sync
    monkeypatch.setattr(chatgpt_sync, "run_live_sync", functools.partial(
        real, transport=fake.transport(), clock=clock, sleep=clock.sleep, wall=time.time))
    with TestClient(create_app(settings)) as api:
        seen: dict = {}

        def hook(op, _req):
            if op == "get_conversation" and not seen:
                seen.update(api.get("/api/chatgpt/status").json()["running"] or {})
                seen["job"] = api.get(f"/api/jobs/{seen.get('job_id')}").json()

        fake.on_request = hook
        job_id = api.post("/api/chatgpt/sync", json={}, headers={"X-Requested-With": "organizer"}).json()["job_id"]
        job = api.app.state.runner.wait(job_id, timeout=60)
        assert job["status"] == "succeeded" and job["result"]["live_sync"]["conversations_imported"] == 38
        assert seen["job_id"] == job_id and seen["job_kind"] == "chatgpt_sync"
        assert seen["job"]["stage"] == "fetch" and "details fetched" in (seen["job"]["message"] or "")
        assert api.get("/api/chatgpt/status").json()["running"] is None
        assert api.get("/api/status").json()["live_sync"]["last_run"]["conversations_imported"] == 38


def test_cli_partial_run_prints_batches_and_exits_0(tmp_path, monkeypatch):
    import functools

    from organizer import pipeline
    from organizer.cli import app as cli_app
    from typer.testing import CliRunner

    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", env_with()["ORGANIZER_CHATGPT_ACCESS_TOKEN"])
    monkeypatch.setenv("ORGANIZER_LIVE_SYNC_ENABLED", "true")
    monkeypatch.setenv("ORGANIZER_LIVE_SYNC_BATCH_SIZE", "2")
    monkeypatch.setattr(pipeline, "run_pipeline", lambda *a, **k: {"stages": {}})
    args = ["--config", str(tmp_path / "missing.yaml"), "--data-dir", str(tmp_path / "data")]
    real = chatgpt_sync.run_live_sync
    for as_json in (True, False):
        fake = FakeChatGPT()
        fake.convs = dict(list(fake.convs.items())[:5])
        fake.names = {}

        def hook(op, _req, fake=fake):
            if op == "get_conversation" and fake.count(op) == 4:
                fake.statuses[op] = (429, {}, b"{}")

        fake.on_request = hook
        clock = FakeClock()
        monkeypatch.setattr(chatgpt_sync, "run_live_sync", functools.partial(
            real, transport=fake.transport(), clock=clock, sleep=clock.sleep, wall=lambda: WALL))
        data = tmp_path / "data"
        if data.exists():
            import shutil

            shutil.rmtree(data)
        r = CliRunner().invoke(cli_app, [*args, "sync", *(["--json"] if as_json else [])])
        assert r.exit_code == 0, r.output
        if as_json:
            live_out = json.loads(r.stdout)["live_sync"]
            assert live_out["status"] == "partial" and live_out["issue"]["code"] == "rate_limited"
            assert live_out["conversations_imported"] == 3 and live_out["import_id"]
        else:
            assert "conversations imported" in r.stdout and "batch 1 committed" in r.output and no_canary(r.output)


# --------------------------------------------------------------------------- queue order and settings


def test_detail_order_newest_first_across_categories():
    def item(cid, t):
        return Listed(cid, t, None, None, False, None)

    def stored(live_update=None, updated=None, checked=None, missing=False):
        return _Stored(updated, live_update, checked, missing, None, False)

    listed = {c: item(c, t) for c, t in (("new-old", 100.0), ("changed-new", 500.0), ("missing-mid", 300.0),
                                         ("new-tie-b", 400.0), ("new-tie-a", 400.0), ("unversioned-1", None),
                                         ("unversioned-2", 200.0), ("deferred-1", 900.0), ("deferred-2", 800.0),
                                         ("same", 50.0))}
    index = {"changed-new": stored(live_update=450.0), "missing-mid": stored(missing=True, updated=10.0),
             "unversioned-1": stored(updated=5.0, checked="2026-01-02T00:00:00Z"),
             "unversioned-2": stored(checked="2026-01-01T00:00:00Z"), "same": stored(live_update=50.0)}
    deferred = {"deferred-1": "2026-02-02T00:00:00Z", "deferred-2": "2026-02-01T00:00:00Z"}
    assert select_details(listed, index, deferred) == [
        "changed-new", "new-tie-a", "new-tie-b", "missing-mid", "new-old", "unversioned-2", "unversioned-1",
        "deferred-2", "deferred-1"]


def test_batch_and_pace_settings(monkeypatch, tmp_path):
    missing = tmp_path / "none.yaml"
    monkeypatch.delenv("ORGANIZER_LIVE_SYNC_BATCH_SIZE", raising=False)
    cfg = load_settings(missing).live_sync
    assert cfg.batch_size == 50 and cfg.detail_min_interval_seconds == 3.0 and cfg.min_interval_seconds == 2.0
    monkeypatch.setenv("ORGANIZER_LIVE_SYNC_BATCH_SIZE", "7")
    assert load_settings(missing).live_sync.batch_size == 7
    monkeypatch.setenv("ORGANIZER_LIVE_SYNC_BATCH_SIZE", "0")
    with pytest.raises(ValidationError):
        load_settings(missing)
    monkeypatch.delenv("ORGANIZER_LIVE_SYNC_BATCH_SIZE")
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text("live_sync:\n  detail_min_interval_seconds: 4\n")
    assert load_settings(yaml_path).live_sync.detail_min_interval_seconds == 4.0
