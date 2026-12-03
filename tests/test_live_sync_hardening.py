"""Live sync after review: one odd object never wedges later runs, every terminal path keeps its cooldown, pause and
summary, and the 429, heartbeat and progress edge cases (mock ChatGPT, synthetic data only).

Each test names the review finding it guards (M1, M2, L1-L11) or the test gap it fills (L13).
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from chatgpt_fakes import COOKIE_VALUE, WALL, FakeChatGPT, FakeClock, env_with
from fixtures.make_fixture_export import PROJECT_IDS
from organizer.config import LiveSyncCfg
from organizer.discovery import chatgpt_sync
from organizer.discovery.chatgpt_sync import _parse_iso
from organizer.integrations import export_importer
from organizer.integrations.chatgpt_auth import load_credentials
from organizer.integrations.chatgpt_reader import (
    ChatGPTReader,
    LiveSyncError,
    parse_retry_after,
)
from organizer.integrations.export_importer import _children
from test_live_sync_batching import (
    _newest_first,
    detail_requests,
    kw,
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
