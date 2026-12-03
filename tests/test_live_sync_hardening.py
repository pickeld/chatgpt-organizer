"""Live sync after review: one odd object never wedges later runs, every terminal path keeps its cooldown, pause and
summary, and the 429, heartbeat and progress edge cases (mock ChatGPT, synthetic data only).

Each test names the review finding it guards (M1, M2, L1-L11) or the test gap it fills (L13).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import re
import sqlite3
import threading
import time
import types

import pytest
from chatgpt_fakes import COOKIE_VALUE, WALL, FakeChatGPT, FakeClock, env_with
from fixtures.make_fixture_export import PROJECT_IDS
from organizer import services
from organizer.api import jobs as jobs_mod
from organizer.api.jobs import JobContext
from organizer.config import LiveSyncCfg
from organizer.discovery import chatgpt_sync
from organizer.discovery.chatgpt_sync import _iso, _parse_iso, _update_state
from organizer.integrations import export_importer
from organizer.integrations.chatgpt_auth import load_credentials
from organizer.integrations.chatgpt_reader import (
    ChatGPTReader,
    LiveSyncError,
    parse_retry_after,
)
from organizer.integrations.export_importer import _children
from organizer.storage.db import utcnow
from test_live_sync_batching import (
    _newest_first,
    detail_requests,
    kw,
    read_other,
    run,
    synthetic,
)
from test_service_chatgpt_sync import JSON_CT, project_members

FIN, HOME = PROJECT_IDS["finance"], PROJECT_IDS["home"]
HUGE = "1" + "0" * 400  # a JSON integer larger than any float


@pytest.fixture
def live(settings):
    settings.live_sync.enabled = True
    return settings


def _state(db):
    return chatgpt_sync.load_state(db)


def _deferred(db, kind="conversations"):
    return set((_state(db).get("deferred") or {}).get(kind) or {})


def _fetched(fake):
    return [r.url.path.rsplit("/", 1)[1] for r in fake.requests if "/conversation/" in r.url.path]


def _override(fake, cid, raw: str):
    fake.detail_override[cid] = (200, JSON_CT, raw.encode())


# --------------------------------------------------------------------------- M1: one odd object is skipped


def test_a_lone_surrogate_in_a_title_is_stored_as_a_replacement_character(db, live):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()
    victim = _newest_first(fake)[7]
    body = json.dumps(dict(fake.convs[victim], title="Trip plan PLACEHOLDER"))
    _override(fake, victim, body.replace("PLACEHOLDER", "\\ud83d", 1))
    s = run(db, live, fake)["summary"]
    assert s["status"] == "succeeded" and s["conversations_imported"] == 38 and s["snapshot_id"]
    assert db.scalar("SELECT title FROM conversations WHERE id = ?", (victim,)) == "Trip plan \ufffd"


def test_a_lone_surrogate_in_a_project_name_is_stored_as_a_replacement_character(db, live):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()
    pid = next(iter(fake.names))
    fake.names[pid] = "Finance PLACEHOLDER"
    items = [{"gizmo": {"gizmo": {"id": p, "display": {"name": n}}}} for p, n in fake.names.items()]
    raw = json.dumps({"items": items, "cursor": None}).replace("PLACEHOLDER", "\\ud83d", 1)
    fake.statuses["list_projects"] = (200, JSON_CT, raw.encode())
    s = run(db, live, fake)["summary"]
    assert s["status"] == "succeeded" and s["conversations_imported"] == 38 and s["snapshot_id"]
    assert db.scalar("SELECT current_name FROM projects WHERE id = ?", (pid,)) == "Finance \ufffd"


def _odd_attachments(fake, cid):
    d = json.loads(json.dumps(fake.convs[cid]))
    node = next(n for n in d["mapping"].values() if isinstance(n.get("message"), dict)
                and (n["message"].get("author") or {}).get("role") == "user"
                and not (n["message"].get("metadata") or {}).get("is_visually_hidden_from_conversation"))
    node["message"].setdefault("metadata", {})["attachments"] = 3
    return json.dumps(d)


def _huge_update_time(fake, cid):
    raw = json.dumps(fake.convs[cid])
    return raw.replace(f'"update_time": {json.dumps(fake.convs[cid]["update_time"])}', f'"update_time": {HUGE}', 1)


def _huge_leaf_time(fake, cid):
    d = json.loads(json.dumps(fake.convs[cid]))
    d["current_node"] = None
    leaf = next(n for n in d["mapping"].values() if isinstance(n.get("message"), dict)
                and not _children(n, d["mapping"]))
    leaf["message"]["create_time"] = 1.5
    return json.dumps(d).replace('"create_time": 1.5', f'"create_time": {HUGE}', 1)


@pytest.mark.parametrize("odd", [_odd_attachments, _huge_update_time, _huge_leaf_time],
                         ids=["attachments_number", "huge_update_time", "huge_leaf_create_time"])
def test_odd_values_in_a_validated_detail_are_tolerated(db, live, odd):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()
    victim = next(c for c in _newest_first(fake)[7:] if any(
        isinstance(n.get("message"), dict) and not _children(n, fake.convs[c]["mapping"])
        for n in fake.convs[c]["mapping"].values()))
    raw = odd(fake, victim)
    assert raw != json.dumps(fake.convs[victim])
    _override(fake, victim, raw)
    for _ in range(2):
        s = run(db, live, fake)["summary"]
        assert s["status"] == "succeeded" and s["snapshot_id"], s
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE id = ?", (victim,)) == 1


@pytest.mark.parametrize("where", ["evidence", "write"])
def test_an_unstorable_detail_is_skipped_deferred_and_retried_last(db, live, monkeypatch, where):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()
    victim = _newest_first(fake)[7]  # in the second batch
    if where == "write":
        real = export_importer.parse_conversation

        def odd(obj, **k):
            if obj.get("conversation_id") == victim:
                raise TypeError("an odd value")
            return real(obj, **k)

        monkeypatch.setattr(export_importer, "parse_conversation", odd)
    else:
        real = chatgpt_sync.project_membership

        def odd(conv):
            if conv.get("conversation_id") == victim and "mapping" in conv:
                raise OverflowError("an odd value")
            return real(conv)

        monkeypatch.setattr(chatgpt_sync, "project_membership", odd)
    res = run(db, live, fake)
    s = res["summary"]
    assert s["status"] == "partial" and s["issue"]["code"] == "coverage_unverified" and s["snapshot_id"]
    assert s["details_fetched"] == 38 and s["conversations_imported"] == 37
    assert any("could not be stored" in w for w in res["import"]["warnings"])
    assert db.scalar("SELECT COUNT(*) FROM conversations") == 37
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE id = ?", (victim,)) == 0
    assert db.scalar("SELECT status FROM imports WHERE id = ?", (s["import_id"],)) == "succeeded"
    assert _deferred(db) == {victim} and "current_run" not in _state(db)
    monkeypatch.undo()
    fake.requests.clear()
    s = run(db, live, fake)["summary"]
    assert _fetched(fake)[-1] == victim and s["status"] == "succeeded"
    assert db.scalar("SELECT COUNT(*) FROM conversations WHERE id = ?", (victim,)) == 1 and _deferred(db) == set()


def test_an_unstorable_project_is_skipped_and_the_batch_commits(db, live, monkeypatch):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()
    bad = min(fake.names)
    real = export_importer._apply_provider_project

    def odd(c, run_, project, **k):
        if project.id == bad:
            real(c, run_, project, **k)  # half written, then rolled back alone
            raise ValueError("an odd value")
        return real(c, run_, project, **k)

    monkeypatch.setattr(export_importer, "_apply_provider_project", odd)
    res = run(db, live, fake)
    s = res["summary"]
    assert s["status"] == "partial" and s["issue"]["code"] == "coverage_unverified"
    assert s["conversations_imported"] == 38 and any("project name(s)" in w for w in res["import"]["warnings"])
    assert bad in _deferred(db, "projects")
    named = {r["id"]: r["name_known"] for r in db.query("SELECT id, name_known FROM projects")}
    assert all(named[p] for p in fake.names if p != bad and fake.names[p])
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action = 'project.provider_metadata' AND entity_id = ?",
                     (bad,)) == 0


def test_every_detail_unstorable_stops_and_pauses_the_run(db, live, monkeypatch):
    live.live_sync.batch_size = 5

    def odd(*_a, **_k):
        raise TypeError("a systematic shape change")

    monkeypatch.setattr(export_importer, "parse_conversation", odd)
    fake = FakeChatGPT()
    s = run(db, live, fake)["summary"]
    assert s["status"] == "partial" and s["issue"] == {"code": "upstream_changed", "operation": "get_conversation",
                                                       "http_status": 200}
    assert detail_requests(fake) == chatgpt_sync.OBJECT_FAILURE_LIMIT and s["conversations_imported"] == 0
    assert _state(db)["paused"] is True


# --------------------------------------------------------------------------- L1: terminal paths keep the cooldown


def _rate_limited_at(fake, n, retry_after):
    def hook(op, _req):
        if op == "get_conversation" and fake.count(op) == n:
            fake.statuses[op] = (429, {"retry-after": retry_after}, b"{}")

    fake.on_request = hook


def test_a_retire_failure_after_a_429_keeps_the_cooldown_and_summary(db, live, monkeypatch):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()
    _rate_limited_at(fake, 8, "7200")

    def boom(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(services, "_retire_stale_names", boom)
    s = run(db, live, fake)["summary"]
    state = _state(db)
    assert s["status"] == "partial" and s["issue"]["code"] == "rate_limited" and state["last_run"] == s
    assert state["retry_at"] == _iso(WALL + 7200) and "current_run" not in state
    monkeypatch.undo()
    later = chatgpt_sync.run_live_sync(db, live, actor="scheduler", unattended=True,
                                       **kw(FakeChatGPT(), wall=lambda: WALL + 3600))
    assert later["skipped"] == "rate_limited"


def test_a_failing_writer_fail_keeps_the_cooldown(db, live, monkeypatch):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()
    _rate_limited_at(fake, 8, "")
    real = export_importer._write_provider_detail
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 7:  # the first detail of the tail flush (the first chat alone, then 5)
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)

    def fail_boom(self, error):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(export_importer, "_write_provider_detail", flaky)
    monkeypatch.setattr(export_importer.ProviderWriter, "fail", fail_boom)
    s = run(db, live, fake)["summary"]
    state = _state(db)
    assert s["status"] == "failed" and s["issue"]["code"] == "import_failed" and s["conversations_imported"] == 6
    assert state["retry_at"] == _iso(WALL + 900) and state["last_run"] == s and "current_run" not in state


def test_a_crash_after_a_stop_keeps_the_cooldown_and_summary(db, live, monkeypatch):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()
    _rate_limited_at(fake, 8, "600")

    def boom(*_a, **_k):
        raise RuntimeError("a bug after the stop")

    monkeypatch.setattr(chatgpt_sync, "_checkpoint", boom)
    with pytest.raises(chatgpt_sync.LiveSyncCrashed):
        run(db, live, fake)
    state = _state(db)
    assert state["retry_at"] == _iso(WALL + 900) and "current_run" not in state
    assert state["last_run"]["status"] == "failed" and state["last_run"]["issue"]["code"] == "rate_limited"
    assert state["last_run"]["import_id"] == db.scalar("SELECT id FROM imports")


def test_a_crash_without_a_stop_only_clears_the_marker(db, live, monkeypatch):
    previous = chatgpt_sync.summary(utcnow(), "succeeded")
    chatgpt_sync.record_run(db, previous, actor="seed")

    def boom(*_a, **_k):
        raise RuntimeError("a bug")

    monkeypatch.setattr(chatgpt_sync, "_checkpoint", boom)
    with pytest.raises(chatgpt_sync.LiveSyncCrashed):
        run(db, live, FakeChatGPT())
    state = _state(db)
    assert state["last_run"] == previous and "current_run" not in state and "retry_at" not in state


# --------------------------------------------------------------------------- L2, L3, L11: the reader's 429 rules


def test_a_429_retry_with_no_deadline_left_stays_rate_limited(db, live):
    live.live_sync.max_requests_per_run = 1000
    fake = FakeChatGPT(convs=synthetic(400), names={})
    clock = FakeClock()
    start = {"t": None}
    state = {"armed": False, "retry": False}

    def hook(op, _req):
        if start["t"] is None:
            start["t"] = clock.now
        if op != "get_conversation":
            return
        if state["retry"]:
            clock.now += 1.0  # the retry would answer after the deadline
            fake.statuses.pop(op, None)
            state["retry"] = False
        elif not state["armed"] and clock.now - start["t"] >= 880:
            clock.now = start["t"] + 893.5  # this 429 answers at 893.5 s of a 900 s deadline: wait 6 s
            state["armed"] = state["retry"] = True
            fake.statuses[op] = (429, {"retry-after": "5"}, b"{}")

    fake.on_request = hook
    s = chatgpt_sync.run_live_sync(db, live, actor="test", **kw(fake, clock=clock,
                                                                 wall=lambda: WALL + clock.now - 1000.0))["summary"]
    assert state["armed"] and s["status"] == "partial" and s["issue"]["code"] == "rate_limited"
    assert _parse_iso(_state(db)["retry_at"]) >= WALL + 893.5 + 900 - 1


def test_a_retry_that_runs_out_of_time_re_raises_the_429():
    clock = FakeClock()
    cfg = LiveSyncCfg(fetch_deadline_seconds=100.0)
    fake = FakeChatGPT(statuses={"list_conversations": (429, {"retry-after": "5"}, b"{}")})
    r = ChatGPTReader(load_credentials(env_with()), "bearer_only", cfg, transport=fake.transport(), clock=clock,
                      sleep=clock.sleep, wall=lambda: WALL)
    r.live_run = True

    def hook(op, _req):
        if fake.count(op) == 2:
            clock.now += 1000  # the retry answers after the deadline

    fake.on_request = hook

    async def go():
        try:
            await r.conversations_page(0, 10)
        except LiveSyncError as e:
            return e
        finally:
            await r.aclose()

    e = asyncio.run(go())
    assert e.code == "rate_limited" and e.http_status == 429 and fake.count("list_conversations") == 2


def test_a_cached_session_exchange_429_is_not_retried_again():
    fake = FakeChatGPT(statuses={"session_exchange": (429, {"retry-after": "5"}, b"{}")})
    clock = FakeClock()
    r = ChatGPTReader(load_credentials(env_with(token=None, cookie=COOKIE_VALUE)), "session_context",
                      LiveSyncCfg(), transport=fake.transport(), clock=clock, sleep=clock.sleep, wall=lambda: WALL)
    r.live_run = True

    async def go():
        try:
            await r.conversations_page(0, 10)
        except LiveSyncError as e:
            return e
        finally:
            await r.aclose()

    e = asyncio.run(go())
    assert e.code == "rate_limited" and e.operation == "session_exchange"
    assert fake.count("session_exchange") == 3 and r.retries == 2 and clock.slept == [5.0, 10.0]


def test_an_http_date_retry_after_without_a_zone_is_gmt(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        for value in ("Fri, 15 Jan 2027 08:00:30 -0000", "Fri Jan 15 08:00:30 2027"):
            now = 1_800_000_000.0  # 2027-01-15T08:00:00Z
            assert parse_retry_after(value, now) == now + 30, value
    finally:
        monkeypatch.undo()
        time.tzset()


# --------------------------------------------------------------------------- L4, L9, L10: what a run reports


def test_conflicts_resolved_in_the_final_fallback_are_reported(db, live):
    fake = FakeChatGPT()
    cid = project_members(fake, FIN)[0]
    fake.project_override[HOME] = (200, JSON_CT, json.dumps({"items": [fake._item(fake.convs[cid])],
                                                              "cursor": None}).encode())
    fake.detail_missing = {cid}  # its detail 404s: resolved only in the final listed fallback
    res = run(db, live, fake)
    assert any("more than one project" in w for w in res["import"]["warnings"])


def test_a_listing_stop_keeps_the_project_deferral(db, live):
    fake = FakeChatGPT()
    pids = sorted(fake.names)
    fake.project_override[pids[0]] = (403, JSON_CT, b'{"detail": "forbidden"}')  # skipped
    fake.project_override[pids[1]] = (429, {}, b"{}")  # a hard stop
    s = run(db, live, fake)["summary"]
    assert s["status"] == "failed" and s["issue"]["code"] == "rate_limited" and s["import_id"] is None
    assert s["projects_seen"] == len(fake.names) and s["conversations_seen"] > 0
    assert pids[0] in _deferred(db, "projects") and _state(db)["retry_at"] == _iso(WALL + 900)


@pytest.mark.parametrize("limit", ["deadline", "requests"])
def test_a_budget_stop_names_the_limit_that_ended_it(db, live, limit):
    fake = FakeChatGPT()
    clock = FakeClock()
    if limit == "deadline":
        def hook(op, _req):
            if op == "get_conversation" and detail_requests(fake) == 3:
                clock.now += 10_000

        fake.on_request = hook
    else:
        live.live_sync.max_requests_per_run = 30  # the listings fit their share; the details do not
    res = chatgpt_sync.run_live_sync(db, live, actor="test", **kw(fake, clock=clock))
    s = res["summary"]
    assert s["status"] == "partial" and s["issue"]["code"] == "budget_exhausted"
    expected = "fetch time limit reached" if limit == "deadline" else "request budget used up"
    assert any(w.startswith(expected) for w in res["import"]["warnings"]), res["import"]["warnings"]


# --------------------------------------------------------------------------- L5: the probe's cooldown


def test_a_probe_429_stores_at_least_the_15_minute_cooldown(db, live):
    fake = FakeChatGPT(statuses={"list_conversations": (429, {"retry-after": "5"}, b"{}")})
    clock = FakeClock()
    chatgpt_sync.run_probe(db, live, "bearer_only", actor="t", transport=fake.transport(), env=env_with(),
                           clock=clock, sleep=clock.sleep, wall=lambda: WALL)
    assert _state(db)["retry_at"] == _iso(WALL + 900)
    later = chatgpt_sync.run_live_sync(db, live, actor="scheduler", unattended=True,
                                       **kw(FakeChatGPT(), wall=lambda: WALL + 6))
    assert later["skipped"] == "rate_limited"


def test_a_probe_rechecks_the_cooldown_under_the_lock(db, live, monkeypatch):
    real_lock = chatgpt_sync.outbound_lock

    @contextlib.contextmanager
    def racing_lock(s):
        # a live run that held the lock stores its 429 cooldown and releases just now
        chatgpt_sync.record_run(db, chatgpt_sync.summary(utcnow(), "partial"), actor="t", retry_at=WALL + 900)
        with real_lock(s):
            yield

    monkeypatch.setattr(chatgpt_sync, "outbound_lock", racing_lock)
    fake = FakeChatGPT(statuses={"list_conversations": (429, {"retry-after": "5"}, b"{}")})
    with pytest.raises(services.CoolingDown):
        chatgpt_sync.run_probe(db, live, "bearer_only", actor="t", transport=fake.transport(), env=env_with(),
                               wall=lambda: WALL)
    assert len(fake.requests) == 0 and _state(db)["retry_at"] == _iso(WALL + 900)


# --------------------------------------------------------------------------- L6: heartbeat


def test_running_stays_visible_through_one_slow_request(db, live):
    live.live_sync.request_timeout_seconds = 300
    clock = FakeClock()
    fake = FakeChatGPT()
    mid: dict = {}

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) == 5:
            clock.now += 150  # a slow body, within the 300 s request timeout
            mid["running"] = chatgpt_sync.live_sync_status(db, live, env=env_with(),
                                                           now=WALL + clock.now - 1000.0)["running"]

    fake.on_request = hook
    s = chatgpt_sync.run_live_sync(db, live, actor="test",
                                   **kw(fake, clock=clock, wall=lambda: WALL + clock.now - 1000.0))["summary"]
    assert s["status"] == "succeeded" and mid["running"] is not None
    assert set(mid["running"]) == set(chatgpt_sync.PROGRESS_FIELDS)


def _set_marker(db, **over):
    marker = {"run_id": "live_x", "job_id": None, "job_kind": None, "started_at": _iso(WALL), "updated_at": _iso(WALL),
              "stage": "fetch", "conversations_seen": 4, "details_total": 0, "details_fetched": 0,
              "conversations_imported": 0, "batches_committed": 0, "requests": 3, "import_id": None, **over}

    def change(state):
        state["current_run"] = marker

    _update_state(db, change)


def test_the_marker_ttl_follows_the_run_and_is_bounded(db, live):
    def running(now):
        return chatgpt_sync.live_sync_status(db, live, env=env_with(), now=now)["running"]

    assert chatgpt_sync.heartbeat_ttl(30) == 120 and chatgpt_sync.heartbeat_ttl(300) == 630
    _set_marker(db)
    assert running(WALL + 120) is not None and running(WALL + 121) is None
    assert running(WALL - 121) is None  # more than the TTL ahead
    _set_marker(db, heartbeat_ttl=330.0)
    assert running(WALL + 300) is not None and running(WALL + 331) is None
    _set_marker(db, heartbeat_ttl=10**9)  # out of bounds: the default applies
    assert running(WALL + 121) is None


def test_the_heartbeat_stays_fresh_through_a_long_retry_wait(db, live):
    fake = FakeChatGPT()
    clock = FakeClock()
    wall = lambda: WALL + clock.now - 1000.0
    seen: dict = {}
    events: list[str] = []

    def hook(op, _req):
        if op == "get_conversation":
            if detail_requests(fake) == 2:
                fake.statuses[op] = (429, {"retry-after": "120"}, b"{}")
            else:
                fake.statuses.pop(op, None)

    async def sleep(s):
        await clock.sleep(s)
        if sum(clock.slept[-12:]) > 110 and "running" not in seen and detail_requests(fake) == 2:
            seen["running"] = chatgpt_sync.live_sync_status(db, live, env=env_with(), now=wall())["running"]
            seen["wall"] = wall()
            seen["message"] = messages[-1]

    messages: list[str] = []
    fake.on_request = hook
    args = kw(fake, wall=wall, clock=clock)
    args["sleep"] = sleep
    s = chatgpt_sync.run_live_sync(db, live, actor="test", progress=lambda _f, m: messages.append(m),
                                   events=events.append, **args)["summary"]
    assert s["status"] == "succeeded" and seen["running"] is not None
    assert seen["wall"] - _parse_iso(seen["running"]["updated_at"]) <= 15
    assert seen["message"] == "Waiting to retry ChatGPT"
    assert any(re.fullmatch(r"live sync: ChatGPT rate-limited the run; waiting \d+ s to retry", e) for e in events)


# --------------------------------------------------------------------------- L7: busy contenders


@pytest.mark.parametrize("wall_kind", ["real", "injected"])
def test_a_busy_contender_never_replaces_the_active_runs_summary(db, live, wall_kind):
    wall = time.time if wall_kind == "real" else (lambda: WALL)
    previous = chatgpt_sync.summary(utcnow(), "succeeded")
    chatgpt_sync.record_run(db, previous, actor="seed")
    fake = FakeChatGPT()
    seen: dict = {}

    def contender():
        seen["b"] = chatgpt_sync.run_live_sync(db, live, actor="b", **kw(FakeChatGPT(), wall=wall))["summary"]
        seen["state"] = _state(db)

    def hook(op, _req):
        if op == "get_conversation" and "b" not in seen:
            t = threading.Thread(target=contender)
            t.start()
            t.join(10)

    fake.on_request = hook
    a = chatgpt_sync.run_live_sync(db, live, actor="a", **kw(fake, wall=wall))["summary"]
    assert a["status"] == "succeeded" and seen["b"]["status"] == "busy"
    assert seen["state"]["last_run"] == previous and seen["state"]["current_run"] is not None
    assert _state(db)["last_run"] == a
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action = 'live_sync.run' AND actor = 'b'") == 1


def test_a_contender_before_the_marker_keeps_the_previous_summary(db, live, monkeypatch):
    previous = chatgpt_sync.summary(utcnow(), "succeeded")
    chatgpt_sync.record_run(db, previous, actor="seed")
    real_index = chatgpt_sync._stored_index
    seen: dict = {}

    def index(db_):
        if "b" not in seen:  # run A holds the outbound lock, its marker is not written yet
            t = threading.Thread(target=lambda: seen.setdefault("b", chatgpt_sync.run_live_sync(
                db, live, actor="b", **kw(FakeChatGPT(), wall=time.time))["summary"]))
            t.start()
            t.join(10)
        return real_index(db_)

    monkeypatch.setattr(chatgpt_sync, "_stored_index", index)
    fake = FakeChatGPT()

    def hook(op, _req):
        if op == "get_conversation" and "mid" not in seen:
            seen["mid"] = chatgpt_sync.live_sync_status(db, live, env=env_with())["last_run"]

    fake.on_request = hook
    chatgpt_sync.run_live_sync(db, live, actor="a", **kw(fake, wall=time.time))
    assert seen["b"]["status"] == "busy" and seen["mid"] == previous


# --------------------------------------------------------------------------- L8: job message per commit


def test_each_committed_batch_reaches_the_job_message(db, live, monkeypatch):
    live.live_sync.batch_size = 5
    clock = FakeClock()
    monkeypatch.setattr(jobs_mod, "time", types.SimpleNamespace(monotonic=clock))
    with db.tx() as c:
        c.execute("INSERT INTO jobs (id, kind, status, progress, created_at) VALUES ('job_b', 'chatgpt_sync', "
                  "'running', 0, ?)", (utcnow(),))
    ctx = JobContext(db, "job_b")
    seen: list[tuple[int, str]] = []

    def on_event(m: str) -> None:
        if (hit := re.search(r"batch \d+ committed; (\d+) conversation", m)) is not None:
            seen.append((int(hit.group(1)), db.scalar("SELECT message FROM jobs WHERE id = 'job_b'")))

    out = chatgpt_sync.run_live_sync(db, live, actor="t", progress=ctx.progress, on_stage=ctx.set_stage,
                                     events=on_event, job_id="job_b", job_kind="chatgpt_sync",
                                     **kw(FakeChatGPT(), clock=clock))
    assert out["summary"]["status"] == "succeeded" and len(seen) == 1 + math.ceil(37 / 5)
    assert all(f"; {k} imported" in (m or "") for k, m in seen), seen


# --------------------------------------------------------------------------- L13: test gaps


def test_a_failed_first_flush_leaves_no_row_and_no_data(db, live, monkeypatch):
    live.live_sync.batch_size = 3
    real = export_importer._write_provider_detail
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:  # the first flush carries the first chat alone
            raise RuntimeError("disk on fire")
        return real(*a, **k)

    monkeypatch.setattr(export_importer, "_write_provider_detail", flaky)
    s = run(db, live, FakeChatGPT())["summary"]
    assert s["status"] == "failed" and s["issue"]["code"] == "import_failed"
    assert s["import_id"] is None and s["snapshot_id"] is None and s["conversations_imported"] == 0
    for table in ("imports", "conversations", "projects", "snapshots"):
        assert db.scalar(f"SELECT COUNT(*) FROM {table}") == 0, table
    actions = {r["action"] for r in db.query("SELECT action FROM audit_log")}
    assert "project.provider_metadata" not in actions and "import.failed" not in actions
    assert "current_run" not in _state(db)


def test_a_failed_finalize_without_any_flush_leaves_no_row(db, live, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("snapshot exploded")

    monkeypatch.setattr(export_importer, "create_snapshot", boom)
    s = run(db, live, FakeChatGPT(convs={}, names={}))["summary"]
    assert s["status"] == "failed" and s["issue"]["code"] == "import_failed" and s["import_id"] is None
    assert db.scalar("SELECT COUNT(*) FROM imports") == 0 and db.scalar("SELECT COUNT(*) FROM snapshots") == 0


def test_stale_details_are_fetched_but_not_counted_as_imported(db, live):
    fake = FakeChatGPT()
    assert run(db, live, fake)["summary"]["status"] == "succeeded"
    live.live_sync.batch_size = 2
    stale = _newest_first(fake)[:3]
    for cid in stale:
        old = dict(fake.convs[cid], update_time=fake.convs[cid]["update_time"] - 86_400)  # older than stored
        _override(fake, cid, json.dumps(old))
        fake.convs[cid]["update_time"] += 10_000  # the listing claims a newer version: selected again
    fake.requests.clear()
    mid: dict = {}

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) == 3:
            mid.update(read_other(lambda: chatgpt_sync.live_sync_status(db, live, env=env_with(),
                                                                         now=WALL)["running"]))

    fake.on_request = hook
    res = run(db, live, fake)
    s = res["summary"]
    # Nothing accepted yet, so each stale detail is flushed on its own: the next one can still become the first.
    assert mid["batches_committed"] == 2 and mid["conversations_imported"] == 0 and mid["details_fetched"] == 2
    assert res["import"]["stats"]["conversations_stale"] == 3
    assert s["conversations_imported"] == s["details_fetched"] - 3


def test_prod_run_1_a_persistent_short_retry_after_after_committed_batches(db, live):
    live.live_sync.batch_size = 5
    fake = FakeChatGPT()

    def hook(op, _req):
        if op == "get_conversation" and detail_requests(fake) == 12:
            fake.statuses[op] = (429, {"retry-after": "5"}, b"{}")

    fake.on_request = hook
    s = run(db, live, fake)["summary"]
    assert s["status"] == "partial" and s["issue"]["code"] == "rate_limited"
    assert s["conversations_imported"] == 11 and s["import_id"] and s["snapshot_id"]
    assert detail_requests(fake) == 14  # the 429 and its two inline retries
    assert _state(db)["retry_at"] == _iso(WALL + 900)
    assert db.scalar("SELECT COUNT(*) FROM conversations") == 11
