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
from organizer import pipeline as pipeline_mod
from organizer import services
from organizer.classification.results import not_provisional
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
from organizer.storage.db import loads, utcnow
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
    assert mid["convs"] == 11 and mid["snapshots"] == 0  # the first chat alone, then two batches of 5
    assert len(mid["imports"]) == 1 and mid["imports"][0]["status"] == "running"
    assert mid["imports"][0]["source_sha256"].startswith("live:")
    running = mid["status"]["running"]
    assert running["stage"] == "fetch" and running["details_total"] == 38 and running["details_fetched"] == 12
    assert running["conversations_imported"] == 11 and running["batches_committed"] == 3
    assert running["import_id"] == mid["imports"][0]["id"] and running["conversations_seen"] == 38
    assert running["job_id"] is None and running["job_kind"] is None and running["requests"] > 0
    assert set(running) == set(chatgpt_sync.PROGRESS_FIELDS) and no_canary(mid["dump"])
    s = res["summary"]
    assert s["status"] == "succeeded" and s["conversations_imported"] == s["details_fetched"] == 38
    assert s["import_id"] == mid["imports"][0]["id"]
    assert db.scalar("SELECT COUNT(*) FROM imports") == 1 and db.scalar("SELECT COUNT(*) FROM snapshots") == 1
    assert res["import"]["stats"]["write_batches"] == 1 + math.ceil(37 / 5)
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action = 'import.completed'") == 1
    assert len(snapshot_rows(db, s["snapshot_id"])) == 38
    assert "current_run" not in chatgpt_sync.load_state(db)
    assert chatgpt_sync.live_sync_status(db, live, env=env_with(), now=WALL)["running"] is None


def test_default_batch_publishes_the_first_chat_at_once_then_50(db, live):
    assert live.live_sync.batch_size == 50
    fake = FakeChatGPT(convs=synthetic(60), names={})
    counts: dict = {}

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) in (2, 51, 52):
            counts[detail_requests(fake)] = read_other(lambda: db.scalar("SELECT COUNT(*) FROM conversations"))

    fake.on_request = hook
    res = run(db, live, fake)
    assert counts == {2: 1, 51: 1, 52: 51}
    assert res["summary"]["conversations_imported"] == 60 and res["import"]["stats"]["write_batches"] == 3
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
    assert 1 < res["import"]["stats"]["write_batches"] <= math.ceil(38 / 2) + 1  # staged bytes reset per batch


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
        assert res["import"]["stats"]["write_batches"] == (1 if read == 0 else 1 + math.ceil((read - 1) / 5))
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
        if calls["n"] == 5:  # the third batch (the first chat alone, then 3)
            raise RuntimeError("disk on fire with a title in it")
        return real(*a, **k)

    monkeypatch.setattr(export_importer, "_write_provider_detail", flaky)
    res = run(db, live, FakeChatGPT())
    s = res["summary"]
    assert s["status"] == "failed" and s["issue"]["code"] == "import_failed" and not res["landed"]
    assert s["import_id"] and s["snapshot_id"] is None and s["conversations_imported"] == 4
    row = db.one("SELECT status, error FROM imports WHERE id = ?", (s["import_id"],))
    assert row["status"] == "failed" and row["error"] == "RuntimeError: import failed"
    assert db.scalar("SELECT COUNT(*) FROM conversations") == 4 and db.scalar("SELECT COUNT(*) FROM snapshots") == 0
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


def test_the_drain_after_a_failed_import_reports_the_verify_stage(db, live, monkeypatch):
    live.live_sync.batch_size = 10
    seen = {}
    real = chatgpt_sync._drain

    async def watching(prog):
        seen["stage"] = prog.marker["stage"]
        await real(prog)

    def boom(*_a, **_k):
        raise RuntimeError("snapshot exploded")

    monkeypatch.setattr(chatgpt_sync, "_drain", watching)
    monkeypatch.setattr(export_importer, "create_snapshot", boom)
    res = run(db, live, FakeChatGPT())
    assert res["summary"]["issue"]["code"] == "import_failed" and seen["stage"] == "verify"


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
    assert row["status"] == "running" and db.scalar("SELECT COUNT(*) FROM conversations") == 4
    assert db.scalar("SELECT COUNT(*) FROM snapshots") == 0
    assert chatgpt_sync.live_sync_status(db, live, env=env_with(), now=WALL)["running"] is not None
    assert chatgpt_sync.live_sync_status(db, live, env=env_with(), now=WALL + 500)["running"] is None
    fake.on_request = None
    fake.requests.clear()
    s = run(db, live, fake)["summary"]
    assert s["status"] == "succeeded" and detail_requests(fake) == 38 - 4  # committed comparable bodies skipped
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
    _set_marker(db, _marker(updated_at=_iso(time.time())))
    busy = chatgpt_sync.summary(utcnow(), "busy", issue={"code": "busy", "operation": None, "http_status": None})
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


# --------------------------------------------------------------------------- live classification previews


def wait_for(fn, timeout: float = 30.0):
    """Poll `fn` on another thread's connection (real time) until it returns something truthy."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = read_other(fn)
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def previews(db) -> dict[str, str]:
    """conversation id -> latest result id, for latest results that are live sync previews."""
    return {r["conversation_id"]: r["id"] for r in db.query(
        "SELECT r.conversation_id, r.id FROM classification_results r "
        f"WHERE r.is_latest = 1 AND NOT {not_provisional('r')}")}


def _with_new_chats(n: int) -> tuple[FakeChatGPT, str]:
    """The fixture account plus `n` new synthetic chats that are newer than everything else."""
    fake = FakeChatGPT()
    newest = max(v["update_time"] for v in fake.convs.values() if v.get("update_time"))
    for i, (cid, c) in enumerate(synthetic(n).items()):
        c["update_time"] = newest + 1000 + i
        fake.convs[cid] = c
    return fake, f"synthetic-{n - 1:04d}"


@pytest.mark.parametrize("seeded", [False, True], ids=["fresh", "seeded"])
def test_first_chat_is_classified_before_the_next_batch_and_any_snapshot(db, live, tmp_path, monkeypatch, seeded):
    from organizer.intelligence import project_profiler

    if seeded:
        import_export(db, make_fixture_export(tmp_path / "export.zip"), actor="test")
        pipeline_mod.run_pipeline(db, live)
    base_snapshots = db.scalar("SELECT COUNT(*) FROM snapshots")
    profiles = {"n": 0}
    real_profiles = project_profiler.build_profiles

    def counting(*a, **k):
        profiles["n"] += 1
        return real_profiles(*a, **k)

    monkeypatch.setattr(project_profiler, "build_profiles", counting)
    assert live.live_sync.batch_size == 50
    fake, first = _with_new_chats(60)
    seen: dict = {}

    def hook(op, _req):
        if op != "get_conversation":
            return
        n = detail_requests(fake)
        if n == 3 and "first" not in seen:  # held here until the first chat's preview is visible elsewhere
            seen["first"] = wait_for(lambda: previews(db).get(first))
            seen.update(read_other(lambda: {
                "snapshots": db.scalar("SELECT COUNT(*) FROM snapshots"),
                "new_chats": db.scalar("SELECT COUNT(*) FROM conversations WHERE id LIKE 'synthetic-%'"),
                "listed": services.list_conversations(db, services.ConversationFilters(q=first))["items"],
                "detail": services.conversation_detail(db, first)["result"]}))
        if n == 5 and "running" not in seen:
            seen["running"] = read_other(
                lambda: chatgpt_sync.live_sync_status(db, live, env=env_with(), now=WALL)["running"])

    fake.on_request = hook
    out = chatgpt_sync.run_live_ingest(db, live, actor="test", **kw(fake))
    assert seen["first"] and seen["snapshots"] == base_snapshots and seen["new_chats"] == 1
    assert [i["provisional"] for i in seen["listed"]] == [True]
    assert seen["detail"]["provisional"] is True and seen["detail"]["id"] == seen["first"]
    assert seen["running"]["conversations_classified"] == 1 and seen["running"]["stage"] == "fetch"
    assert out["live_sync"]["status"] == "succeeded" and out["pipeline"]["stages"]["classify"]["count"] > 0
    assert db.scalar("SELECT COUNT(*) FROM snapshots") == base_snapshots + 1  # one final snapshot
    assert profiles["n"] == 1  # previews never profile: only the final pass does
    assert previews(db) == {}  # the full pass replaced every preview
    history = services.conversation_detail(db, first)["history"]
    final, preview = history[0], next(h for h in history if h["id"] == seen["first"])
    assert final["provisional"] is False and preview["provisional"] is True
    assert final["content_hash"] == preview["content_hash"]  # superseded although the content is unchanged


def test_every_committed_batch_is_previewed_and_counted(db, live):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()
    messages: list[str] = []
    res = chatgpt_sync.run_live_sync(db, live, actor="test", progress=lambda _f, m: messages.append(m), **kw(fake))
    s = res["summary"]
    assert s["status"] == "succeeded" and db.scalar("SELECT COUNT(*) FROM snapshots") == 1
    runs = [loads(r["stats"]) for r in db.query("SELECT stats FROM classification_runs ORDER BY rowid")]
    assert len(runs) == 1 + math.ceil(37 / 5)  # one preview run per committed batch
    assert all(r["provisional"] is True and r["import_id"] == s["import_id"] and r["live_run_id"].startswith("live_")
               and r["fingerprint"].startswith("provisional:") and r["gate_open"] is False for r in runs)
    assert len(previews(db)) == 38
    assert db.scalar("SELECT COUNT(*) FROM classification_results WHERE confidence IS NOT NULL") == 0  # uncalibrated
    assert db.scalar("SELECT COUNT(*) FROM classification_results WHERE decision = 'AUTO_MOVE'") == 0
    assert messages[-1] == "Finishing live classification: 38 of 38 imported classified"
    assert no_canary(dump_db(db))


def test_a_rejected_first_detail_lets_the_next_one_be_first(db, live, monkeypatch):
    real = export_importer._write_provider_detail
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("an odd value")
        return real(*a, **k)

    monkeypatch.setattr(export_importer, "_write_provider_detail", flaky)
    fake = FakeChatGPT()
    order = _newest_first(fake)
    seen: dict = {}

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) == 4 and not seen:
            seen["previews"] = wait_for(lambda: previews(db) or None)
            seen["convs"] = read_other(lambda: db.scalar("SELECT COUNT(*) FROM conversations"))

    fake.on_request = hook
    s = run(db, live, fake)["summary"]
    assert set(seen["previews"]) == {order[1]} and seen["convs"] == 1
    assert s["conversations_imported"] == 37 and order[0] not in previews(db)


def test_listing_only_runs_enqueue_nothing(db, live, monkeypatch):
    fake = FakeChatGPT(convs=synthetic(6), names={})
    assert run(db, live, fake)["summary"]["conversations_imported"] == 6
    runs = db.scalar("SELECT COUNT(*) FROM classification_runs")
    calls: list = []
    monkeypatch.setattr(pipeline_mod, "run_live_batch", lambda *a, **k: calls.append(a) or {"classified": []})
    s = run(db, live, fake)["summary"]  # nothing changed: only listing observations are written
    assert s["status"] == "succeeded" and s["details_fetched"] == 0 and calls == []
    assert db.scalar("SELECT COUNT(*) FROM classification_runs") == runs


def test_a_rolled_back_batch_is_never_previewed(db, live, monkeypatch):
    live.live_sync.batch_size = 3
    real = export_importer._write_provider_detail
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 5:
            raise RuntimeError("disk on fire")
        return real(*a, **k)

    monkeypatch.setattr(export_importer, "_write_provider_detail", flaky)
    res = run(db, live, FakeChatGPT())
    s = res["summary"]
    assert s["issue"]["code"] == "import_failed" and s["snapshot_id"] is None and not res["landed"]
    committed = {r[0] for r in db.query("SELECT id FROM conversations")}
    assert len(committed) == 4 and set(previews(db)) == committed  # committed work drained, nothing else


@pytest.mark.parametrize("kind", ["429", "budget"])
def test_stopped_runs_preview_what_they_committed_and_keep_the_cooldown_at_the_stop(db, live, monkeypatch, kind):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()
    clock = FakeClock()
    now = {"t": WALL}

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) == 8:
            if kind == "budget":
                clock.now += 10_000  # past the fetch deadline
            else:
                fake.statuses["get_conversation"] = (429, {}, b"{}")

    fake.on_request = hook
    real_drain = chatgpt_sync._drain

    async def long_drain(prog):
        now["t"] += 5_000  # the local preview work after the stop takes a long time
        await real_drain(prog)

    monkeypatch.setattr(chatgpt_sync, "_drain", long_drain)
    res = chatgpt_sync.run_live_sync(db, live, actor="test", **kw(fake, clock=clock, wall=lambda: now["t"]))
    s = res["summary"]
    assert s["status"] == "partial" and s["issue"]["code"] == ("rate_limited" if kind == "429" else "budget_exhausted")
    assert s["conversations_imported"] == 7 and len(previews(db)) == 7 and res["landed"]
    assert chatgpt_sync.load_state(db).get("retry_at") == (_iso(WALL + 900) if kind == "429" else None)


def test_a_slow_preview_never_delays_fetching_and_the_drain_keeps_the_heartbeat(db, live, monkeypatch):
    monkeypatch.setattr(chatgpt_sync, "DRAIN_HEARTBEAT_SECONDS", 0.05)
    live.live_sync.batch_size = 5
    release = threading.Event()
    real_batch = pipeline_mod.run_live_batch

    def slow(*a, **k):
        release.wait(30)
        return real_batch(*a, **k)

    monkeypatch.setattr(pipeline_mod, "run_live_batch", slow)
    fake = FakeChatGPT()
    seen: dict = {}
    real_drain = chatgpt_sync._drain

    async def observed_drain(prog):
        def observe():
            seen["requests"] = detail_requests(fake)
            seen["previews"] = len(read_other(lambda: previews(db)))
            seen["recorded"] = read_other(lambda: (chatgpt_sync.load_state(db).get("last_run", {}).get("status"),
                                                   db.scalar("SELECT COUNT(*) FROM snapshots")))
            first = read_other(lambda: chatgpt_sync.load_state(db)["current_run"])
            time.sleep(2.2)
            seen["markers"] = (first, read_other(lambda: chatgpt_sync.load_state(db)["current_run"]))
            seen["running"] = read_other(
                lambda: chatgpt_sync.live_sync_status(db, live, env=env_with(), now=time.time())["running"])
            release.set()

        t = threading.Thread(target=observe)
        t.start()
        await real_drain(prog)
        t.join(10)

    monkeypatch.setattr(chatgpt_sync, "_drain", observed_drain)
    res = chatgpt_sync.run_live_sync(db, live, actor="test", **kw(fake, wall=time.time))
    assert seen["requests"] == 38 and seen["previews"] == 0  # every detail fetched while no preview had finished
    assert seen["recorded"] == ("succeeded", 1)  # snapshot and summary are stored before the drain
    first, later = seen["markers"]
    assert first["stage"] == later["stage"] == "verify" and later["updated_at"] > first["updated_at"]
    assert seen["running"] is not None and seen["running"]["stage"] == "verify"
    s = res["summary"]
    assert s["status"] == "succeeded" and s["details_fetched"] == 38 and len(previews(db)) == 38
    assert "current_run" not in chatgpt_sync.load_state(db)


def test_a_held_pipeline_guard_turns_previews_into_a_warning(db, live, monkeypatch):
    monkeypatch.setattr(pipeline_mod, "LIVE_BATCH_GUARD_TIMEOUT", 0.2)
    held, done = threading.Event(), threading.Event()

    def holder():
        with pipeline_mod.pipeline_guard(db):
            held.set()
            done.wait(30)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(10)
    try:
        res = run(db, live, FakeChatGPT(convs=synthetic(8), names={}))
    finally:
        done.set()
        t.join(10)
    s = res["summary"]
    assert s["status"] == "succeeded" and res["landed"] and previews(db) == {}
    assert any("preview failed" in w and "PipelineBusy" in w for w in res["import"]["warnings"])


def test_a_failing_preview_is_a_sanitized_warning_not_an_import_failure(db, live, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("a secret title in the error")

    monkeypatch.setattr(pipeline_mod, "run_live_batch", boom)
    res = run(db, live, FakeChatGPT(convs=synthetic(8), names={}))
    s = res["summary"]
    assert s["status"] == "succeeded" and s["issue"] is None and res["landed"]
    warnings = [w for w in res["import"]["warnings"] if "preview" in w]
    assert len(warnings) == 1 and "RuntimeError" in warnings[0]
    assert "secret" not in json.dumps(res["import"]) and "secret" not in dump_db(db)


def test_interrupted_previews_stay_badged_never_planned_and_the_full_pass_replaces_them(db, live):
    from organizer.classification.confidence_calibrator import (
        current_scoring_fingerprint,
    )
    from organizer.evaluation import runner
    from organizer.evaluation.labels import upsert_label
    from organizer.execution._policy_check import latest_human_decisions
    from organizer.execution.planner import generate_plan

    live.live_sync.batch_size = 3
    fake = FakeChatGPT()

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) == 6:
            wait_for(lambda: len(previews(db)) >= 4 or None)  # the first chat alone, then a batch of 3
            raise _Abort()

    fake.on_request = hook
    with pytest.raises(_Abort):
        run(db, live, fake)
    left = previews(db)
    assert len(left) == 4 and db.scalar("SELECT COUNT(*) FROM snapshots") == 0
    rows = services.list_conversations(db)["items"]
    assert {r["id"] for r in rows if r["provisional"]} == set(left)

    cid, rid = min(left.items())
    target = next(p for p in (FIN, PRT, HOME) if p != db.scalar(
        "SELECT current_project_id FROM conversations WHERE id = ?", (cid,)))
    services.submit_review(db, cid, "choose", project_id=target, reviewer="owner", result_id=rid)
    label = dict(db.one("SELECT id, project_id, created_at FROM labels WHERE conversation_id = ?", (cid,)))
    plan = loads(db.scalar("SELECT summary FROM plans WHERE id = ?", (generate_plan(db, live, actor="t"),)))
    assert plan["skipped"].get("provisional") == 4 and plan["items"] == 0  # previews never feed a plan
    assert current_scoring_fingerprint(db) is None  # preview runs never set the scoring scale
    other = sorted(left)[1]
    upsert_label(db, other, FIN, source="import")
    collected = runner._collect(db, "default", None)
    assert collected.gold == [] and collected.unclassified == 2  # no calibration sample from a preview

    fake.on_request = None
    out = chatgpt_sync.run_live_ingest(db, live, actor="test", **kw(fake))
    assert out["live_sync"]["status"] == "succeeded" and previews(db) == {}
    latest = db.one("SELECT id, content_hash FROM classification_results WHERE conversation_id = ? AND is_latest = 1",
                    (cid,))
    assert latest["id"] != rid and latest["content_hash"] == db.scalar(
        "SELECT content_hash FROM classification_results WHERE id = ?", (rid,))
    assert dict(db.one("SELECT id, project_id, created_at FROM labels WHERE conversation_id = ?", (cid,))) == label
    decision = latest_human_decisions(db, cid)[latest["id"]]  # the human decision carries over unchanged content
    assert decision["action"] == "choose" and decision["chosen_project_id"] == target
    assert cid not in {i["conversation_id"] for i in services.review_queue(db, limit=500)["items"]}
    with pytest.raises(services.Conflict):  # a delayed decision on the replaced preview
        services.submit_review(db, cid, "accept", reviewer="owner", result_id=rid)
    assert db.scalar("SELECT COUNT(*) FROM review_decisions WHERE conversation_id = ?", (cid,)) == 1
    assert current_scoring_fingerprint(db) is not None


def test_pipeline_guard_is_reentrant_and_excludes_other_threads_and_processes(db, settings):
    import fcntl

    from organizer.pipeline import PipelineBusy, pipeline_guard, run_pipeline

    def contend(timeout: float) -> str:
        try:
            with pipeline_guard(db, timeout=timeout):
                return "acquired"
        except PipelineBusy:
            return "busy"

    with pipeline_guard(db), pipeline_guard(db, timeout=0):  # re-entrant in the holding thread
        assert read_other(lambda: contend(0.1)) == "busy"
    assert read_other(lambda: contend(0.1)) == "acquired"

    # Another process: an flock on the guard file, outside this process's own bookkeeping.
    with open(f"{db.path}.pipeline-lock", "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        assert contend(0.1) == "busy"
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    assert contend(0.1) == "acquired"

    # An ordinary run waits for the guard instead of failing.
    held, release, box = threading.Event(), threading.Event(), {}

    def holder():
        with pipeline_guard(db):
            held.set()
            release.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(10)
    runner = threading.Thread(target=lambda: box.setdefault("out", run_pipeline(db, settings, stages=["analyze"])))
    runner.start()
    time.sleep(0.2)
    assert "out" not in box
    release.set()
    runner.join(30)
    t.join(10)
    assert box["out"]["order"] == ["analyze"]


def test_provisional_retrieval_never_uses_a_chat_as_evidence_for_its_own_project(seeded_db, settings, monkeypatch):
    from conftest import FIN as SEED_FIN
    from conftest import P3D as SEED_P3D
    from organizer.classification.candidate_retrieval import (
        RetrievalContext,
        _cos,
        _unit,
    )
    from organizer.llm.factory import make_embedder
    from organizer.models import NO_MATCH

    pipeline_mod.run_pipeline(seeded_db, settings)
    emb = make_embedder(settings)
    ctx = RetrievalContext(seeded_db, emb, provisional=True)
    assert all(not m for m in ctx._member_ids.values())  # no member messages were loaded
    ctx.prefetch(["c-fin-1"])
    vec = ctx._cache["c-fin-1"].vec
    ctx._project_vec[SEED_FIN] = vec  # worst case: the stored profile vectors are this very chat
    ctx._profile_vec[SEED_FIN] = vec
    ctx._project_vec[SEED_P3D] = vec
    own = ctx._raw("c-fin-1", SEED_FIN)
    others = _unit(sum(ctx._stored[m].vec for m in ("c-fin-2", "c-fin-3")))
    assert own["semantic_alignment"] == pytest.approx(_cos(vec, others))  # leave-one-out: the other members
    assert own["semantic_alignment"] < 0.99 and own["representative_similarity"] < 0.99
    assert ctx._raw("c-fin-1", SEED_P3D)["semantic_alignment"] == pytest.approx(1.0, abs=1e-5)  # not its project
    cands = ctx.candidates("c-fin-1")
    assert cands[-1].project_id == NO_MATCH and any(c.is_current for c in cands)

    # The chat's own stored data changes nothing about its own project: the same features without it.
    real = RetrievalContext._load_stored_members

    def without_the_chat(self):
        real(self)
        self._stored.pop("c-fin-1", None)

    monkeypatch.setattr(RetrievalContext, "_load_stored_members", without_the_chat)
    blind = RetrievalContext(seeded_db, emb, provisional=True)
    blind.prefetch(["c-fin-1"])
    unaware, aware = blind._raw("c-fin-1", SEED_FIN), RetrievalContext._raw(ctx, "c-fin-1", SEED_FIN)
    for f in ("semantic_alignment", "intent_alignment", "representative_similarity", "title_similarity"):
        assert aware[f] == pytest.approx(unaware[f], abs=1e-6), f
    assert aware["unique_entities"] == pytest.approx(unaware["unique_entities"], abs=0.05)  # idf moves slightly


def test_a_chat_that_just_left_a_project_is_still_scored_leave_one_out_against_it(seeded_db, settings):
    """A live run publishes its snapshot before the final pass rebuilds profiles: a chat that left a project in this
    run is still inside that project's stored vector and profile, so its preview must score it leave-one-out."""
    from conftest import FIN as SEED_FIN
    from conftest import P3D as SEED_P3D
    from organizer.classification.candidate_retrieval import (
        RetrievalContext,
        _cos,
        _unit,
    )
    from organizer.discovery.snapshots import create_snapshot
    from organizer.llm.factory import make_embedder

    old = create_snapshot(seeded_db, None, source="provider", is_complete=True)
    pipeline_mod.run_pipeline(seeded_db, settings)  # profiles and project vectors are built on `old`
    with seeded_db.tx() as c:  # the move lands, and the run's snapshot is published before any profile rebuild
        c.execute("UPDATE conversations SET current_project_id = ? WHERE id = 'c-fin-1'", (SEED_P3D,))
    create_snapshot(seeded_db, None, source="provider", is_complete=True)
    ctx = RetrievalContext(seeded_db, make_embedder(settings), provisional=True)
    prof = ctx.projects[SEED_FIN].profile
    assert prof.snapshot_id == old
    for ids in (prof.representative_conversation_ids, prof.outlier_conversation_ids):  # an ordinary member
        ids[:] = [i for i in ids if i != "c-fin-1"]
    ctx.prefetch(["c-fin-1"])
    assert ctx._contains("c-fin-1", SEED_FIN) and ctx._contains("c-fin-1", SEED_P3D)
    vec = ctx._cache["c-fin-1"].vec
    ctx._project_vec[SEED_FIN] = vec  # worst case: FIN's stored vectors are this very chat
    ctx._profile_vec[SEED_FIN] = vec
    others = _unit(sum(ctx._stored[m].vec for m in ("c-fin-2", "c-fin-3")))
    raw = ctx._raw("c-fin-1", SEED_FIN)
    assert raw["semantic_alignment"] == pytest.approx(_cos(vec, others))
    assert raw["semantic_alignment"] < 0.99 and raw["representative_similarity"] < 0.99


def test_in_project_previews_agree_with_the_final_pass(settings, tmp_path):
    """Previews of chats in named projects score their own project from the other members' stored data: mostly not
    NO_MATCH, and the same leader as the final pass where the final pass finds the chat already well placed."""
    from collections import Counter

    from fixtures.make_fixture_export import PROJECT_NAMES
    from organizer.classification.pipeline import classify_conversations
    from organizer.llm.factory import make_embedder
    from organizer.storage.db import open_db

    db = open_db(tmp_path / "agree.sqlite")
    import_export(db, make_fixture_export(tmp_path / "export.zip"), actor="test")
    with db.tx() as c:
        for k, pid in PROJECT_IDS.items():
            if PROJECT_NAMES.get(k):
                c.execute("UPDATE projects SET current_name = ?, name_known = 1 WHERE id = ?", (PROJECT_NAMES[k], pid))
    pipeline_mod.run_pipeline(db, settings)
    ids = [r[0] for r in db.query("SELECT id FROM conversations WHERE current_project_id IS NOT NULL "
                                  "AND missing_in_source = 0 ORDER BY id")]
    final = {r["conversation_id"]: (r["decision"], r["target_project_id"]) for r in db.query(
        "SELECT conversation_id, decision, target_project_id FROM classification_results WHERE is_latest = 1")}
    with db.tx() as c:  # as if these chats had just changed: no current result, the stored vectors stay
        c.execute("UPDATE classification_results SET is_latest = 0")
    run_id = pipeline_mod.call_maybe_async(classify_conversations, db, settings, None, make_embedder(settings),
                                           conversation_ids=ids,
                                           provisional={"live_run_id": "live_x", "import_id": None})
    preview = {r["conversation_id"]: (r["decision"], r["target_project_id"]) for r in db.query(
        "SELECT conversation_id, decision, target_project_id FROM classification_results WHERE run_id = ?",
        (run_id,))}
    assert set(preview) == set(ids)
    decisions = Counter(d for d, _t in preview.values())
    assert decisions["NO_MATCH"] <= len(ids) // 2, decisions
    clear = [cid for cid in ids if final[cid][0] == "ALREADY_CORRECT"]
    assert len(clear) >= 5
    agree = [cid for cid in clear if preview[cid] == final[cid]]
    assert len(agree) >= 0.9 * len(clear), (preview, final)
    db.close()


def test_a_first_sync_preview_uses_known_metadata_and_may_abstain(db, settings):
    from organizer.classification.pipeline import classify_conversations
    from organizer.llm.factory import make_embedder
    from organizer.storage.repo import insert_simple_conversation, upsert_project

    upsert_project(db, "g-p-garden000000000000000000000000001", "Garden")
    insert_simple_conversation(db, "c-new", "Tomato seedlings", None, [("user", "When do I transplant tomatoes?")])
    run_id = pipeline_mod.call_maybe_async(classify_conversations, db, settings, None, make_embedder(settings),
                                           conversation_ids=["c-new"], provisional={"live_run_id": "live_x",
                                                                                    "import_id": None})
    stats = loads(db.scalar("SELECT stats FROM classification_runs WHERE id = ?", (run_id,)))
    assert stats["provisional"] is True and stats["fingerprint"].startswith("provisional:")
    row = db.one("SELECT * FROM classification_results WHERE run_id = ?", (run_id,))
    assert row["confidence"] is None and row["decision"] != "AUTO_MOVE"
    assert "NO_MATCH" in row["candidates"]


def test_api_serves_the_provisional_flag_and_refuses_a_stale_review(settings):
    from conftest import seed
    from fastapi.testclient import TestClient
    from organizer.api.app import create_app
    from organizer.classification.pipeline import classify_conversations
    from organizer.llm.factory import make_embedder
    from organizer.storage.db import open_db

    db = open_db(settings.db_path)
    seed(db)
    run_id = pipeline_mod.call_maybe_async(classify_conversations, db, settings, None, make_embedder(settings),
                                           conversation_ids=["c-un-1"],
                                           provisional={"live_run_id": "live_x", "import_id": None})
    rid = db.scalar("SELECT id FROM classification_results WHERE run_id = ?", (run_id,))
    with TestClient(create_app(settings)) as api:
        items = api.get("/api/conversations", params={"q": "c-un-1"}).json()["items"]
        assert [i["provisional"] for i in items] == [True]
        assert api.get("/api/conversations", params={"q": "c-un-2"}).json()["items"][0]["provisional"] is False
        detail = api.get("/api/conversations/c-un-1").json()
        assert detail["result"]["provisional"] is True and detail["history"][0]["provisional"] is True
        pipeline_mod.run_pipeline(db, settings, stages=["classify"])  # the full pass replaces the preview
        detail = api.get("/api/conversations/c-un-1").json()
        assert detail["result"]["provisional"] is False
        assert [h["provisional"] for h in detail["history"] if h["id"] == rid] == [True]
        h = {"X-Requested-With": "organizer"}
        stale = api.post("/api/review/c-un-1", json={"action": "skip", "result_id": rid}, headers=h)
        assert stale.status_code == 409 and stale.json()["result_id"] == rid
        current = detail["result"]["id"]
        ok = api.post("/api/review/c-un-1", json={"action": "skip", "result_id": current}, headers=h)
        assert ok.status_code == 200
        legacy = api.post("/api/review/c-un-1", json={"action": "skip"}, headers=h)
        assert legacy.status_code == 200
        status = api.get("/api/status").json()
        assert status["live_sync"]["classification_revision"] and status["scheduler"]["next_run_reason"] is None
    db.close()


# --------------------------------------------------------------------------- review fixes: provisional run lookups


def _vm_steps(db, fn) -> int:
    """SQLite virtual machine steps (in thousands) `fn` costs on this thread's connection: deterministic, unlike
    wall time."""
    steps = [0]

    def tick() -> int:
        steps[0] += 1
        return 0

    db.conn.set_progress_handler(tick, 1000)
    try:
        fn()
    finally:
        db.conn.set_progress_handler(None, 0)
    return steps[0]


def _history(db, n_runs: int, n_convs: int = 120) -> None:
    """`n_convs` conversations (half REVIEW), each with one latest result, and `n_runs` classification runs (every
    other one a preview) carrying older results: run history grows, the latest results stay the same."""
    from organizer.storage.repo import insert_simple_conversation, upsert_project

    upsert_project(db, FIN, "Finance")
    for i in range(n_convs):
        insert_simple_conversation(db, f"c-{i:04d}", f"Chat {i}", None, [("user", f"question {i}")])
    hashes = {r["id"]: r["content_hash"] for r in db.query("SELECT id, content_hash FROM conversations")}
    cols = ("id, run_id, conversation_id, target_project_id, raw_score, candidates, features, evidence, "
            "contradictions, verification_status, decision, decision_reasons, content_hash, is_latest, created_at")
    with db.tx() as c:
        for i in range(n_runs):
            prov = i % 2
            stats = json.dumps({"provisional": True, "fingerprint": "provisional:x"} if prov else {"fingerprint": "x"})
            c.execute("INSERT INTO classification_runs (id, started_at, status, stats, provisional) VALUES (?,?,?,?,?)",
                      (f"crun-{i:05d}", utcnow(), "succeeded", stats, prov))
            for k in range(4):
                cid = f"c-{(4 * i + k) % n_convs:04d}"
                c.execute(f"INSERT INTO classification_results ({cols}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (f"res-{i:05d}-{k}", f"crun-{i:05d}", cid, FIN, 0.5, "[]", "{}", "[]", "[]", "SKIPPED",
                           "REVIEW", "[]", hashes[cid], 0, "2026-01-01T00:00:00Z"))
        for n, cid in enumerate(sorted(hashes)):
            c.execute(f"INSERT INTO classification_results ({cols}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (f"res-latest-{n:04d}", f"crun-{n % max(1, n_runs):05d}", cid, FIN, 0.5, "[]", "{}", "[]",
                       "[]", "SKIPPED", "REVIEW" if n % 2 else "NO_MATCH", "[]", hashes[cid], 1,
                       "2026-02-01T00:00:00Z"))


def test_provisional_lookups_do_not_grow_with_the_run_history(tmp_path):
    from organizer.storage.db import open_db

    costs = {}
    for n_runs in (40, 4000):
        d = open_db(tmp_path / f"h{n_runs}.sqlite")
        _history(d, n_runs)
        costs[n_runs] = (
            _vm_steps(d, lambda d=d: services.review_queue(d, limit=200, preview=True)),
            _vm_steps(d, lambda d=d: services.list_conversations(d, services.ConversationFilters())),
            _vm_steps(d, lambda d=d: services.conversation_detail(d, "c-0001")),
        )
        assert services.review_queue(d, limit=200, preview=True)["total"] == 60
        d.close()
    small, big = costs[40], costs[4000]
    assert all(b <= 2 * s + 5 for s, b in zip(small, big, strict=True)), costs


def test_migration_0006_backfills_the_provisional_flag(tmp_path):
    from organizer.storage.db import Database

    d = Database(tmp_path / "old.sqlite")
    d.migrate()
    with d.tx() as c:  # back to the 0005 schema: no provisional column yet
        c.execute("DROP INDEX idx_runs_provisional")
        c.execute("DROP INDEX idx_results_run")
        c.execute("DROP INDEX idx_results_latest")
        c.execute("ALTER TABLE classification_runs DROP COLUMN provisional")
        c.execute("DELETE FROM schema_migrations WHERE version = '0006_provisional_runs'")
        for rid, stats in (("crun-prev", '{"provisional": true}'), ("crun-final", '{"fingerprint": "x"}'),
                           ("crun-legacy", None), ("crun-odd", "not json")):
            c.execute("INSERT INTO classification_runs (id, started_at, status, stats) VALUES (?,?,?,?)",
                      (rid, utcnow(), "succeeded", stats))
    assert d.migrate() == ["0006_provisional_runs"]
    flags = {r[0]: r[1] for r in d.query("SELECT id, provisional FROM classification_runs")}
    assert flags == {"crun-prev": 1, "crun-final": 0, "crun-legacy": 0, "crun-odd": 0}
    d.close()


# --------------------------------------------------------------------------- review fixes: previews whose import did not land


def test_previews_of_a_run_whose_import_failed_are_replaced_in_the_same_tick(db, live, monkeypatch):
    monkeypatch.setattr(pipeline_mod, "LIVE_KEYWORD_MIN_DOCS", 0)  # previews store their analyses
    live.live_sync.batch_size = 10

    def boom(*_a, **_k):
        raise RuntimeError("snapshot exploded")

    monkeypatch.setattr(export_importer, "create_snapshot", boom)
    out = run_sync(db, live, actor="test", min_file_age=0, live_kwargs=kw(FakeChatGPT()))
    assert out["live_sync"]["issue"]["code"] == "import_failed" and db.scalar("SELECT COUNT(*) FROM snapshots") == 0
    assert out["pending_before_pipeline"] == 38 and out["pipeline"] is not None
    assert previews(db) == {} and db.scalar("SELECT COUNT(*) FROM classification_results WHERE is_latest = 1") == 38


def test_previews_left_by_a_crash_are_replaced_by_a_tick_that_does_not_land(db, live, monkeypatch):
    monkeypatch.setattr(pipeline_mod, "LIVE_KEYWORD_MIN_DOCS", 0)
    live.live_sync.batch_size = 3
    fake = FakeChatGPT()

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) == 6:
            wait_for(lambda: len(previews(db)) >= 4 or None)  # the first chat alone, then a batch of 3
            raise _Abort()

    fake.on_request = hook
    with pytest.raises(_Abort):
        run(db, live, fake)
    assert len(previews(db)) == 4
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE analyzed_hash = content_hash") == 4  # not "changed"

    def cooling(state):
        state["retry_at"] = _iso(4_000_000_000.0)  # the next tick's live step is skipped: nothing lands

    _update_state(db, cooling)
    fake.on_request = None
    out = run_sync(db, live, actor="scheduler", min_file_age=0, live_kwargs=kw(fake))
    assert out["live_sync"] == {"skipped": "rate_limited"} and out["pending_before_pipeline"] == 4
    assert out["pipeline"] is not None and previews(db) == {}


def test_pending_spares_only_the_previews_of_the_live_run_in_progress(seeded_db, settings):
    from organizer.classification.pipeline import classify_conversations
    from organizer.discovery.sync import pending_conversations
    from organizer.llm.factory import make_embedder

    pipeline_mod.run_pipeline(seeded_db, settings)
    assert pending_conversations(seeded_db) == 0
    with seeded_db.tx() as c:
        c.execute("UPDATE classification_results SET is_latest = 0 WHERE conversation_id = 'c-un-1'")
    pipeline_mod.call_maybe_async(classify_conversations, seeded_db, settings, None, make_embedder(settings),
                                  conversation_ids=["c-un-1"],
                                  provisional={"live_run_id": "live_now", "import_id": None})
    assert set(previews(seeded_db)) == {"c-un-1"}
    _set_marker(seeded_db, _marker(run_id="live_now", updated_at=_iso(time.time())))
    assert pending_conversations(seeded_db) == 0  # the run in progress replaces its own previews when it lands
    _set_marker(seeded_db, _marker(run_id="live_now", updated_at=_iso(time.time() - 3600)))
    assert pending_conversations(seeded_db) == 1  # its heartbeat stopped: it died
    _set_marker(seeded_db, _marker(run_id="live_other", updated_at=_iso(time.time())))
    assert pending_conversations(seeded_db) == 1


# --------------------------------------------------------------------------- review fixes: first-detail flushes


@pytest.mark.parametrize("bad", [4, 5, 6])
def test_rejected_newest_details_stop_the_run_no_sooner_than_whole_batches(db, live, monkeypatch, bad):
    """The newest details are flushed one by one until one is accepted; like the 50-detail batch they stand in for,
    a few unstorable ones among them never stop or pause the run."""
    assert live.live_sync.batch_size == 50
    real = export_importer._write_provider_detail
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] <= bad:
            raise ValueError("an odd value in a new chat format")
        return real(*a, **k)

    monkeypatch.setattr(export_importer, "_write_provider_detail", flaky)
    fake = FakeChatGPT()
    res = run(db, live, fake)
    s = res["summary"]
    assert res["landed"] and detail_requests(fake) == 38 and s["conversations_imported"] == 38 - bad
    assert (s["issue"] or {}).get("code") != "upstream_changed" and not chatgpt_sync.load_state(db).get("paused")


def test_a_preview_after_a_stale_first_detail(db, live):
    from test_live_sync_hardening import _override

    fake = FakeChatGPT()
    assert run(db, live, fake)["summary"]["status"] == "succeeded"
    stale, changed = _newest_first(fake)[:2]
    old = dict(fake.convs[stale], update_time=fake.convs[stale]["update_time"] - 86_400)  # older than stored
    _override(fake, stale, json.dumps(old))
    fake.convs[stale]["update_time"] += 20_000  # the listing claims a newer version: fetched first
    fake.convs[changed].update(title="Renamed chat", update_time=fake.convs[changed]["update_time"] + 10_000)
    before = {r[0] for r in db.query("SELECT id FROM classification_runs")}
    res = run(db, live, fake)
    assert res["summary"]["status"] == "succeeded" and res["import"]["stats"]["conversations_stale"] == 1
    runs = [r["id"] for r in db.query("SELECT id FROM classification_runs ORDER BY rowid") if r["id"] not in before]
    first = {r[0] for r in db.query("SELECT conversation_id FROM classification_results WHERE run_id = ?", (runs[0],))}
    assert first == {changed}  # the stale detail was not accepted: the next usable one went first, alone
    assert db.scalar("SELECT COUNT(*) FROM classification_results WHERE conversation_id = ? AND run_id IN "
                     f"({','.join('?' * len(runs))})", (stale, *runs)) == 0


# --------------------------------------------------------------------------- review fixes: the drain after the summary


@pytest.mark.parametrize("kind", ["none", "429", "401", "cloudflare"])
def test_a_kill_during_the_preview_drain_keeps_the_snapshot_summary_cooldown_and_pause(db, live, monkeypatch, kind):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()
    if kind != "none":
        response = STOPS[kind][0]

        def hook(op, _req):
            if op == "get_conversation" and detail_requests(fake) == 8:
                fake.statuses["get_conversation"] = response

        fake.on_request = hook

    async def dying_drain(prog):  # the process dies (OOM kill, redeploy) while previews are still being made
        prog.worker.cancel()
        prog.worker.join(30)
        raise _Abort()

    monkeypatch.setattr(chatgpt_sync, "_drain", dying_drain)
    with pytest.raises(_Abort):
        run(db, live, fake)
    state = chatgpt_sync.load_state(db)
    last = state["last_run"]
    assert db.scalar("SELECT COUNT(*) FROM snapshots") == 1
    assert db.scalar("SELECT status FROM imports") == "succeeded" and last["snapshot_id"] and "checkpoint" in state
    assert last["status"] == ("succeeded" if kind == "none" else "partial")
    assert state.get("retry_at") == (_iso(WALL + 900) if kind == "429" else None)
    assert bool(state.get("paused")) is (kind in ("401", "cloudflare"))
    if kind != "none":
        assert last["issue"]["code"] == STOPS[kind][1] and state.get("pause_code") in (None, STOPS[kind][1])

    # After a restart (the marker's heartbeat expired): the next scheduled run honours the cooldown and the pause.
    monkeypatch.undo()
    live.live_sync.enabled = True
    fake.requests.clear()
    fake.on_request = None
    fake.statuses.clear()
    out = chatgpt_sync.run_live_sync(db, live, actor="scheduler", unattended=True,
                                     **kw(fake, wall=lambda: WALL + 600))
    if kind == "none":
        assert out["summary"]["status"] == "succeeded" and detail_requests(fake) <= 1
    else:
        assert out["skipped"] == ("rate_limited" if kind == "429" else "paused") and fake.requests == []


def test_ctrl_c_during_a_cli_drain_drops_the_previews_and_clears_the_marker(db, live, monkeypatch):
    live.live_sync.batch_size = 5
    seen = {}

    async def interrupted_drain(prog):  # the owner presses Ctrl-C while `organizer sync` finishes its previews
        seen["stage"] = prog.marker["stage"]
        seen["running"] = chatgpt_sync.active_live_run_id(db, now=WALL)
        raise KeyboardInterrupt

    monkeypatch.setattr(chatgpt_sync, "_drain", interrupted_drain)
    with pytest.raises(KeyboardInterrupt):
        run(db, live, FakeChatGPT())
    assert seen["stage"] == "verify" and seen["running"] is not None
    state = chatgpt_sync.load_state(db)
    assert "current_run" not in state and chatgpt_sync.active_live_run_id(db, now=WALL) is None
    assert state["last_run"]["status"] == "succeeded"  # the run itself was recorded before the drain


def test_a_manual_sync_during_the_drain_after_a_429_is_busy_and_never_replaces_the_summary(db, live, monkeypatch):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) == 8:
            fake.statuses["get_conversation"] = (429, {}, b"{}")

    fake.on_request = hook
    seen: dict = {}
    real_drain = chatgpt_sync._drain

    async def contended(prog):
        seen["contender"] = read_other(lambda: chatgpt_sync.run_live_sync(db, live, actor="owner",
                                                                          **kw(FakeChatGPT())))
        await real_drain(prog)

    monkeypatch.setattr(chatgpt_sync, "_drain", contended)
    res = run(db, live, fake)
    assert res["summary"]["issue"]["code"] == "rate_limited"
    contender = seen["contender"]["summary"]
    assert contender["status"] == "busy" and contender["issue"]["code"] == "busy"
    assert chatgpt_sync.load_state(db)["last_run"] == res["summary"]


def test_each_preview_batch_finished_during_the_drain_is_shown_at_once(db, live, monkeypatch):
    monkeypatch.setattr(chatgpt_sync, "DRAIN_HEARTBEAT_SECONDS", 1000.0)  # no heartbeat tick in this test
    live.live_sync.batch_size = 5
    gate = threading.Semaphore(0)
    real_batch = pipeline_mod.run_live_batch

    def gated(*a, **k):
        gate.acquire(timeout=30)
        return real_batch(*a, **k)

    monkeypatch.setattr(pipeline_mod, "run_live_batch", gated)
    seen: list[int] = []
    real_drain = chatgpt_sync._drain

    def classified() -> int:
        return (chatgpt_sync.load_state(db).get("current_run") or {}).get("conversations_classified", 0)

    async def observed(prog):
        def observe():
            for want in (1, 6):
                gate.release()
                seen.append(wait_for(lambda w=want: classified() >= w and classified()))
            for _ in range(20):
                gate.release()

        t = threading.Thread(target=observe)
        t.start()
        await real_drain(prog)
        t.join(30)

    monkeypatch.setattr(chatgpt_sync, "_drain", observed)
    res = run(db, live, FakeChatGPT())
    assert seen == [1, 6] and res["summary"]["status"] == "succeeded" and len(previews(db)) == 38


def test_a_drain_that_gives_up_reports_every_batch_it_dropped(db, live, monkeypatch):
    from organizer.discovery import live_classify

    monkeypatch.setattr(chatgpt_sync, "DRAIN_LIMIT_SECONDS", 0.2)
    monkeypatch.setattr(chatgpt_sync, "DRAIN_GRACE_SECONDS", 0.2)
    live.live_sync.batch_size = 5
    release = threading.Event()
    real_batch = pipeline_mod.run_live_batch
    workers: list = []

    def stuck(*a, **k):
        release.wait(30)
        return real_batch(*a, **k)

    class Recorded(live_classify.PreviewWorker):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            workers.append(self)

    monkeypatch.setattr(pipeline_mod, "run_live_batch", stuck)
    monkeypatch.setattr(chatgpt_sync, "PreviewWorker", Recorded)
    try:
        res = run(db, live, FakeChatGPT())
    finally:
        release.set()
        for w in workers:
            w.join(30)
    batches = 1 + math.ceil(37 / 5)
    assert res["summary"]["status"] == "succeeded" and res["landed"]
    assert [w for w in res["import"]["warnings"] if "preview" in w] == [
        (f"{batches} live classification preview batch(es) were not run or not waited for (the live sync stopped "
         "waiting); the full pass after the import classifies them")]
    assert "current_run" not in chatgpt_sync.load_state(db)


def test_an_unexpected_error_abandons_the_worker_and_runs_no_queued_batch(db, live, monkeypatch):
    from organizer.discovery import live_classify

    live.live_sync.batch_size = 5
    release = threading.Event()
    calls: list = []
    workers: list = []
    real_batch = pipeline_mod.run_live_batch

    def stuck(*a, **k):
        calls.append(a[2])
        release.wait(30)
        return real_batch(*a, **k)

    class Recorded(live_classify.PreviewWorker):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            workers.append(self)

    def broken(*_a, **_k):
        raise RuntimeError("a bug quoting zebra-canary")

    monkeypatch.setattr(pipeline_mod, "run_live_batch", stuck)
    monkeypatch.setattr(chatgpt_sync, "PreviewWorker", Recorded)
    monkeypatch.setattr(chatgpt_sync._Evidence, "anomalies", broken)
    fake = FakeChatGPT()

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) == 3:
            end = time.monotonic() + 30
            while not calls and time.monotonic() < end:  # the first chat's batch is in progress
                time.sleep(0.01)

    fake.on_request = hook
    with pytest.raises(chatgpt_sync.LiveSyncCrashed):
        run(db, live, fake)
    [worker] = workers
    assert worker.cancelled
    release.set()
    assert worker.join(30)
    assert len(calls) == 1  # the batch in progress finished; the 8 queued ones were dropped
    assert db.scalar("SELECT status FROM imports") == "failed" and db.scalar("SELECT COUNT(*) FROM snapshots") == 0
    assert "zebra-canary" not in dump_db(db)


def test_an_export_upload_during_the_drain_is_not_blocked(db, live, tmp_path, monkeypatch):
    live.live_sync.batch_size = 5
    release = threading.Event()
    real_batch = pipeline_mod.run_live_batch

    def slow(*a, **k):
        release.wait(30)
        return real_batch(*a, **k)

    monkeypatch.setattr(pipeline_mod, "run_live_batch", slow)
    export = make_fixture_export(tmp_path / "export.zip")
    seen: dict = {}
    real_drain = chatgpt_sync._drain

    async def observed(prog):
        seen["upload"] = read_other(lambda: import_export(db, export, actor="owner"))
        release.set()
        await real_drain(prog)

    monkeypatch.setattr(chatgpt_sync, "_drain", observed)
    res = run(db, live, FakeChatGPT())
    upload = services.as_dict(seen["upload"])
    assert upload["snapshot_id"] and res["summary"]["status"] == "succeeded"
    assert db.scalar("SELECT COUNT(*) FROM snapshots") == 2


def test_a_full_preview_queue_drops_the_batch_and_reports_it(db, settings):
    from organizer.discovery.live_classify import PreviewWorker

    inside, gate = threading.Event(), threading.Event()

    def stub(_db, _settings, ids, **_k):
        inside.set()
        gate.wait(30)
        return {"classified": list(ids)}

    worker = PreviewWorker(db, settings, live_run_id="live_x", max_batches=1, run_batch=stub)
    assert worker.submit(["a"], None)
    assert inside.wait(30)
    sent = [worker.submit([cid], None) for cid in ("b", "c", "d")]  # the queue holds max_batches + 1
    gate.set()
    worker.close()
    assert worker.join(30)
    done = sorted(worker.completions(), key=lambda d: d.seq)
    assert sent == [True, True, False]
    assert [(d.seq, d.classified, d.skipped) for d in done] == [
        (1, ("a",), False), (2, ("b",), False), (3, ("c",), False), (4, (), True)]


# --------------------------------------------------------------------------- review fixes: other writers and keywords


def test_classify_one_waits_for_a_preview_batch(seeded_db, settings):
    held, release, box = threading.Event(), threading.Event(), {}

    def holder():
        with pipeline_mod.pipeline_guard(seeded_db):
            held.set()
            release.wait(30)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(10)
    one = threading.Thread(target=lambda: box.setdefault("r", services.classify_one(seeded_db, settings, "c-un-1")))
    one.start()
    time.sleep(0.3)
    assert "r" not in box
    release.set()
    one.join(60)
    t.join(10)
    assert box["r"]["provisional"] is False


def test_a_heuristic_analysis_that_would_not_be_stored_is_never_built(seeded_db, monkeypatch):
    from organizer.intelligence import conversation_analyzer as ca

    built = []
    monkeypatch.setattr(ca, "heuristic_analysis", lambda *a, **k: built.append(1))
    n = pipeline_mod.call_maybe_async(ca.analyze_all, seeded_db, None, conversation_ids=["c-un-1"],
                                      store_heuristic=False)
    assert n == 0 and built == []
    assert seeded_db.scalar("SELECT analyzed_hash FROM conversations WHERE id = 'c-un-1'") is None


def test_classify_one_answers_busy_instead_of_waiting_out_a_whole_pass(seeded_db, settings):
    held, release = threading.Event(), threading.Event()

    def holder():
        with pipeline_mod.pipeline_guard(seeded_db):
            held.set()
            release.wait(30)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert held.wait(10)
        with pytest.raises(services.Conflict):
            services.classify_one(seeded_db, settings, "c-un-1", guard_timeout=0.2)
    finally:
        release.set()
        t.join(10)


def test_a_preview_never_replaces_a_current_result_that_landed_during_its_batch(seeded_db, settings, monkeypatch):
    from organizer.classification import candidate_retrieval
    from organizer.classification.results import (
        latest_row,
        result_from_row,
        write_result,
    )

    db = seeded_db
    pipeline_mod.run_pipeline(db, settings)
    row = latest_row(db, "c-un-1")
    final, final_run = result_from_row(row), row["run_id"]
    with db.tx() as c:
        c.execute("UPDATE classification_results SET is_latest = 0 WHERE conversation_id = 'c-un-1'")
    real_prefetch = candidate_retrieval.RetrievalContext.prefetch

    def prefetch(self, ids):
        if self.provisional:  # another writer (no guard) stores a current result while the batch scores
            landed = final.model_copy(deep=True)
            landed.id = None
            write_result(db, final_run, landed)
        return real_prefetch(self, ids)

    monkeypatch.setattr(candidate_retrieval.RetrievalContext, "prefetch", prefetch)
    out = pipeline_mod.run_live_batch(db, settings, ["c-un-1"], live_run_id="live_x", import_id=None)
    assert out["classified"] == [] and previews(db) == {}
    assert loads(db.scalar("SELECT stats FROM classification_runs WHERE id = ?", (out["run_id"],)))["current"] == 1


def test_a_cold_start_keyword_model_grows_per_batch_and_small_models_store_no_analysis(db, live, monkeypatch):
    from organizer.intelligence.conversation_analyzer import analyze_conversation

    sizes: list[tuple[int, int]] = []
    real = pipeline_mod.run_live_batch

    def recording(db_, settings_, ids, **k):
        sizes.append((len(ids), k["keywords"].n_docs))
        return real(db_, settings_, ids, **k)

    monkeypatch.setattr(pipeline_mod, "run_live_batch", recording)
    fake, first = _with_new_chats(60)

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) == 3:
            wait_for(lambda: previews(db).get(first))  # the first chat's batch ran on a one-conversation model

    fake.on_request = hook
    res = run(db, live, fake)
    assert res["summary"]["conversations_imported"] == 98
    assert sizes == [(1, 1), (50, 51), (47, 98)]
    assert db.scalar("SELECT analyzed_hash FROM conversations WHERE id = ?", (first,)) is None  # not kept
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE analyzed_hash = content_hash") == 97
    pipeline_mod.run_pipeline(db, live)  # the final pass analyses the first chat on the whole corpus
    full = pipeline_mod.call_maybe_async(analyze_conversation, db, None, first, write=False)
    assert loads(db.scalar("SELECT topics FROM conversations WHERE id = ?", (first,))) == full.secondary_topics


# --------------------------------------------------------------------------- review fixes: the review queue


def test_the_review_queue_keeps_a_decision_across_a_same_content_replacement(settings):
    from conftest import FIN as SEED_FIN
    from conftest import seed
    from fastapi.testclient import TestClient
    from organizer.api.app import create_app
    from organizer.classification.results import write_result
    from organizer.models import Candidate, ClassificationResult, Decision
    from organizer.storage.db import open_db
    from organizer.storage.repo import insert_simple_conversation

    db = open_db(settings.db_path)
    seed(db)

    def review_result(run_id: str, *, provisional: bool) -> str:
        with db.tx() as c:
            c.execute("INSERT OR IGNORE INTO classification_runs (id, started_at, status, stats, provisional) "
                      "VALUES (?,?,?,?,?)", (run_id, utcnow(), "succeeded", "{}", int(provisional)))
        h = db.scalar("SELECT content_hash FROM conversations WHERE id = 'c-un-1'")
        rid = write_result(db, run_id, ClassificationResult(
            conversation_id="c-un-1", current_project_id=None, target_project_id=SEED_FIN, raw_score=0.6,
            calibrated_confidence=None, decision=Decision.REVIEW, decision_reasons=["test"],
            model_version="heuristic", content_hash=h,
            candidates=[Candidate(project_id=SEED_FIN, retrieval_score=0.6, features={}),
                        Candidate(project_id="NO_MATCH", retrieval_score=0.4, features={})]))
        with db.tx() as c:  # strictly after every earlier decision
            c.execute("UPDATE classification_results SET created_at = ? WHERE id = ?",
                      (f"2099-01-0{1 + len(created)}T00:00:00Z", rid))
        created.append(rid)
        return rid

    created: list[str] = []
    h = {"X-Requested-With": "organizer"}
    with TestClient(create_app(settings)) as api:
        def is_open() -> bool:
            items = api.get("/api/review", params={"limit": 200}).json()["items"]
            in_queue = "c-un-1" in {i["conversation"]["id"] for i in items}
            assert api.get("/api/stats").json()["review_open"] == int(in_queue)
            return in_queue

        preview = review_result("crun-preview", provisional=True)
        assert is_open()
        ok = api.post("/api/review/c-un-1", json={"action": "accept", "result_id": preview}, headers=h)
        assert ok.status_code == 200 and not is_open()
        review_result("crun-final", provisional=False)  # the full pass: same content, a new REVIEW result
        assert not is_open()
        insert_simple_conversation(db, "c-un-1", "Stock options question", None,
                                   [("user", "What about a different question now?")])
        review_result("crun-final-2", provisional=False)  # the content changed: the decision no longer applies
        assert is_open()
    db.close()
