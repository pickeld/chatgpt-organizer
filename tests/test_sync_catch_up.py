"""One-shot live catch-up runs (scheduler/catch_up.py, scheduler/jobs.py): triggers, vetoes, timing, backoff, the
daily cap, the min-gap, dedupe and the status projection.

Fake UTC time drives everything (the scheduler's clock, the reader's wall clock and pacing sleeps, and the stamps of
summaries and jobs); jitter is fixed. Outbound requests are recorded with the fake time they were sent at, so the
tests assert real sends (and their absence during a cooldown), not only that a date job exists. Mock ChatGPT and
synthetic data only.
"""

from __future__ import annotations

import functools
import threading
import time
from datetime import timedelta

import httpx
import pytest
from chatgpt_fakes import WALL, FakeChatGPT, env_with
from fastapi.testclient import TestClient
from organizer.api import jobs as jobs_mod
from organizer.api import routes_chatgpt
from organizer.api.app import create_app
from organizer.api.jobs import JobRunner
from organizer.config import load_settings
from organizer.discovery import chatgpt_sync
from organizer.discovery import sync as sync_mod
from organizer.discovery.chatgpt_sync import _iso, _parse_iso, record_run
from organizer.scheduler import catch_up
from organizer.scheduler.jobs import (
    DUE_TOLERANCE_SECONDS,
    SYNC_FOLLOWUP_ID,
    SYNC_JOB_ID,
    SyncScheduler,
)
from organizer.storage.db import new_id
from test_service_chatgpt_sync import H

JITTER = 60.0
HOUR = 3600.0
GAP = 300.0  # the default min-gap


class FakeTime:
    """Fake UTC epoch seconds; the reader's pacing sleeps advance it."""

    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now

    async def sleep(self, s: float) -> None:
        self.now += s


@pytest.fixture
def T(monkeypatch):
    t = FakeTime(WALL)
    for mod in (chatgpt_sync, jobs_mod, sync_mod, catch_up):
        monkeypatch.setattr(mod, "utcnow", lambda: _iso(t()))
    return t


@pytest.fixture
def live(settings):
    settings.live_sync.enabled = True
    return settings


class Harness:
    """A real JobRunner and SyncScheduler against the fake ChatGPT, on fake time. Ticks and the one-shot are fired by
    hand (the real APScheduler thread never reaches the fake 2027 times)."""

    def __init__(self, db, settings, T, fake: FakeChatGPT, *, env=None, runner=None):
        self.db, self.settings, self.T, self.fake = db, settings, T, fake
        self.env = env_with() if env is None else env
        self.runner = runner or JobRunner(db)
        self.sends: list[tuple[str, float]] = []
        self.rate_limit: tuple[str, int] | None = None  # (operation, nth request) answered 429, Retry-After 1800
        self.fail_from: tuple[str, int, str] | None = None  # (operation, nth request, "5xx" | "transport") onwards
        fake.on_request = self._hook
        self.sched: SyncScheduler | None = None

    def _hook(self, op, _req):
        self.sends.append((op, self.T()))
        if self.rate_limit and op == self.rate_limit[0] and self.fake.count(op) == self.rate_limit[1]:
            self.fake.statuses[op] = (429, {"retry-after": "1800"}, b"{}")
        if self.fail_from and op == self.fail_from[0] and self.fake.count(op) >= self.fail_from[1]:
            if self.fail_from[2] == "transport":
                raise httpx.ConnectError("synthetic network failure")
            self.fake.statuses[op] = (502, {}, b"{}")

    def live_kwargs(self) -> dict:
        return {"transport": self.fake.transport(), "env": self.env, "clock": self.T, "sleep": self.T.sleep,
                "wall": self.T}

    def scheduler(self) -> SyncScheduler:
        return SyncScheduler(self.db, self.runner, lambda: self.settings, now=self.T, env=self.env,
                             jitter=lambda _attempt: JITTER,
                             sync_kwargs={"min_file_age": 0, "live_kwargs": self.live_kwargs()})

    def start(self, first_run_delay=timedelta(hours=1)) -> SyncScheduler:
        if self.sched is not None:
            self.sched.shutdown()
        self.sched = self.scheduler()
        self.sched.start(first_run_delay=first_run_delay)
        return self.sched

    def tick(self) -> dict:
        """The hourly job (its grid stays where it is)."""
        return self.runner.wait(self.sched.enqueue_sync(), 120)

    def fire(self) -> dict | None:
        """Move time to the armed one-shot and dispatch it."""
        at = self.sched.catch_up_at()
        assert at is not None, self.sched.last_decision
        self.T.now = at
        jid = self.sched.dispatch_catch_up()
        return None if jid is None else self.runner.wait(jid, 120)

    def heal(self) -> None:
        self.rate_limit = self.fail_from = None
        self.fake.statuses.clear()

    def sends_since(self, t: float) -> list[tuple[str, float]]:
        return [s for s in self.sends if s[1] >= t]

    def close(self) -> None:
        if self.sched is not None:
            self.sched.shutdown()
        self.runner.stop()


@pytest.fixture
def h(db, live, T):
    harness = Harness(db, live, T, FakeChatGPT())
    yield harness
    harness.close()


def state(db) -> dict:
    return chatgpt_sync.load_state(db)


def last_run(db) -> dict:
    return state(db)["last_run"]


def retry_at(db) -> float:
    return _parse_iso(state(db)["retry_at"])


def finished(db) -> float:
    return _parse_iso(last_run(db)["finished_at"])


def db_rows(db) -> tuple[list[dict], list[dict]]:
    return ([dict(r) for r in db.query("SELECT * FROM sync_state ORDER BY id")],
            [dict(r) for r in db.query("SELECT * FROM jobs ORDER BY id")])


def sync_jobs(db) -> int:
    return int(db.scalar("SELECT COUNT(*) FROM jobs WHERE kind = 'sync'") or 0)


def attempt(db, T, *, status="partial", code="rate_limited", requests=10, fetched=2, retry_in=1800.0,
            import_id=None, pending=None, pause_code=None, duration=60.0) -> dict:
    """Store a synthetic live attempt the way `run_live_sync` would (persisted state only, no request)."""
    started = _iso(T())
    T.now += duration
    run = chatgpt_sync.summary(started, status, requests=requests, details_fetched=fetched, import_id=import_id,
                               issue=None if code is None else chatgpt_sync._issue(code))
    record_run(db, run, actor="test", retry_at=T() + retry_in if retry_in else None, pause_code=pause_code,
               checkpoint=None if pending is None else {"pending_details": pending})
    return run


# --------------------------------------------------------------------------- end to end, real sends


def test_a_partial_429_runs_once_after_the_cooldown_with_no_send_during_it(h, db, T):
    h.start()
    grid = h.sched._job_ts(SYNC_JOB_ID)
    h.rate_limit = ("get_conversation", 8)
    job = h.tick()
    s = last_run(db)
    assert job["status"] == "succeeded" and s["status"] == "partial" and s["issue"]["code"] == "rate_limited"
    assert s["import_id"] and state(db)["checkpoint"]["pending_details"] > 0
    cooldown = retry_at(db)
    assert h.sched.catch_up_at() == cooldown + JITTER < grid
    info = h.sched.info()
    assert info["next_run_reason"] == "catch_up" and info["next_run"] == _iso(cooldown + JITTER)
    view = catch_up.with_schedule({"enabled": True, "configured": True, "paused": False}, db, h.settings, h.sched,
                                  now=T())
    assert view["next_run"] == {"at": _iso(cooldown + JITTER), "reason": "catch_up"}
    assert view["backlog"] == state(db)["checkpoint"]["pending_details"]

    # An earlier tick during the cooldown still services the inbox, but sends nothing to ChatGPT.
    h.heal()
    T.now = cooldown - 600
    mark = len(h.sends)
    job = h.tick()
    assert job["result"]["live_sync"] == {"skipped": "rate_limited"} and len(h.sends) == mark
    assert h.sched.catch_up_at() == cooldown + JITTER

    res = h.fire()
    assert res["status"] == "succeeded" and res["result"]["live_sync"]["status"] == "succeeded"
    sent = h.sends[mark:]
    assert sent and min(t for _, t in sent) >= cooldown + JITTER
    assert h.sched.catch_up_at() is None and h.sched.last_decision.why == "no_trigger"
    assert h.sched._job_ts(SYNC_JOB_ID) == grid  # the hourly grid never moved
    assert h.sched.info()["next_run_reason"] == "interval"


def test_a_failed_listing_429_chains_with_a_stale_checkpoint(h, db, T):
    h.start()
    h.tick()
    assert last_run(db)["status"] == "succeeded" and state(db)["checkpoint"]["pending_details"] == 0
    assert h.sched.catch_up_at() is None
    T.now += 20 * 60
    h.rate_limit = ("list_conversations", h.fake.count("list_conversations") + 1)
    h.tick()
    s = last_run(db)
    assert s["status"] == "failed" and s["issue"]["code"] == "rate_limited" and s["import_id"] is None
    assert h.sched.catch_up_at() == retry_at(db) + JITTER
    assert catch_up.backlog(state(db)) == 0  # the previous estimate stays
    h.heal()
    mark = len(h.sends)
    assert h.fire()["result"]["live_sync"]["status"] == "succeeded"
    assert min(t for _, t in h.sends[mark:]) >= retry_at(db) + JITTER


def test_a_budget_stop_chains_after_the_min_gap_and_adjacent_ticks_keep_it(h, db, T):
    h.settings.live_sync.max_requests_per_run = 30
    h.start()
    h.tick()
    s = last_run(db)
    assert s["issue"]["code"] == "budget_exhausted" and state(db)["checkpoint"]["pending_details"] > 0
    assert state(db).get("retry_at") is None
    end = finished(db)
    assert h.sched.catch_up_at() == end + GAP + JITTER

    # A tick inside the min-gap skips the live step: no request.
    T.now = end + 120
    mark = len(h.sends)
    assert h.tick()["result"]["live_sync"] == {"skipped": "min_gap"} and len(h.sends) == mark
    assert h.sched.catch_up_at() == end + GAP + JITTER

    h.settings.live_sync.max_requests_per_run = 300
    res = h.fire()
    assert res["result"]["live_sync"]["status"] == "succeeded"
    assert min(t for _, t in h.sends[mark:]) >= end + GAP
    end = finished(db)
    T.now = end + 120
    mark = len(h.sends)
    assert h.tick()["result"]["live_sync"] == {"skipped": "min_gap"} and len(h.sends) == mark
    T.now = end + GAP + 1
    assert "status" in h.tick()["result"]["live_sync"] and len(h.sends) > mark


def test_the_kill_switch_restores_hourly_only_behavior(h, db, T):
    h.settings.organizer.sync.catch_up_enabled = False
    h.settings.live_sync.max_requests_per_run = 30
    h.start()
    h.tick()
    assert last_run(db)["issue"]["code"] == "budget_exhausted"
    assert h.sched.catch_up_at() is None and h.sched.last_decision.why == "catch_up_disabled"
    T.now = finished(db) + 60  # no min-gap without catch-up runs (today's behavior)
    mark = len(h.sends)
    assert "status" in h.tick()["result"]["live_sync"] and len(h.sends) > mark


def test_a_pipeline_failure_behind_a_primary_429_does_not_chain(h, db, T, monkeypatch):
    from organizer import pipeline

    def boom(*_a, **_k):
        raise RuntimeError("pipeline broke")

    monkeypatch.setattr(pipeline, "run_pipeline", boom)
    h.start()
    h.rate_limit = ("get_conversation", 8)
    job = h.tick()
    assert job["status"] == "failed"
    assert last_run(db)["issue"]["code"] == "rate_limited"  # the reported issue is unchanged
    assert h.sched.catch_up_at() is None and h.sched.last_decision.why == "local_failure"


# --------------------------------------------------------------------------- persisted state: timing


@pytest.fixture
def sched(db, live, T):
    harness = Harness(db, live, T, FakeChatGPT())
    yield harness
    harness.close()


def test_positive_and_zero_backlog(sched, db, T):
    s = sched.start()
    attempt(db, T, code="coverage_unverified", import_id="imp_a", pending=12, retry_in=0, fetched=40)
    d = s.reconcile()
    assert d.catch_up.trigger == "pending_details" and s.catch_up_at() == finished(db) + GAP + JITTER
    T.now += HOUR / 2
    attempt(db, T, status="succeeded", code=None, import_id="imp_b", pending=0, retry_in=0, fetched=12)
    assert s.reconcile().why == "no_trigger" and s.catch_up_at() is None
    view = catch_up.with_schedule({"enabled": True, "configured": True, "paused": False}, db, sched.settings, s,
                                  now=T())
    assert view["backlog"] == 0 and view["next_run"]["reason"] == "interval"
    assert sched.sends == []


def test_coverage_or_incomplete_inventory_alone_never_chains(sched, db, T):
    s = sched.start()
    attempt(db, T, code="coverage_unverified", import_id="imp_a", pending=0, retry_in=0, fetched=40)
    assert s.reconcile().why == "no_trigger"
    # A failed attempt that landed nothing: the older checkpoint's backlog is not this attempt's.
    attempt(db, T, status="succeeded", code=None, import_id="imp_b", pending=7, retry_in=0, fetched=40)
    attempt(db, T, status="failed", code="transport_error", retry_in=0, fetched=0)
    assert s.reconcile().why == "no_trigger" and s.catch_up_at() is None


@pytest.mark.parametrize(("kw", "why"), [
    ({"status": "busy", "code": "busy"}, "busy"),
    ({"status": "failed", "code": "not_configured", "requests": 0}, "not_configured"),
    ({"code": "credential_echo", "import_id": "imp_x", "pending": 5}, "credential_echo"),
    ({"status": "failed", "code": "token_expired", "pause_code": "token_expired"}, "paused"),
    ({"status": "failed", "code": "import_failed", "pending": 5}, "import_failed"),
    ({"code": "pipeline_failed", "import_id": "imp_x", "pending": 5}, "pipeline_failed"),
])
def test_every_attempt_veto(sched, db, T, kw, why):
    s = sched.start()
    attempt(db, T, **kw)
    assert s.reconcile().why == why and s.catch_up_at() is None


@pytest.mark.parametrize("why", ["disabled", "not_configured", "catch_up_disabled", "paused", "no_scheduler"])
def test_every_configuration_veto(db, live, T, why):
    env = env_with()
    if why == "disabled":
        live.live_sync.enabled = False
    elif why == "not_configured":
        env = {}
    elif why == "catch_up_disabled":
        live.organizer.sync.catch_up_enabled = False
    attempt(db, T, pause_code="token_expired" if why == "paused" else None)
    harness = Harness(db, live, T, FakeChatGPT(), env=env)
    try:
        if why == "no_scheduler":
            d = catch_up.plan(db, live, now=T(), configured=True, scheduler_active=False, first_tick=lambda _t: None)
            assert d.why == why and harness.scheduler().reconcile() is None
            return
        s = harness.start()
        assert s.last_decision.why == why and s.catch_up_at() is None
        view = catch_up.with_schedule({"enabled": live.live_sync.enabled, "configured": bool(env),
                                       "paused": why == "paused"}, db, live, s, now=T())
        if why in ("disabled", "not_configured", "paused"):
            assert view["next_run"] is None  # no automatic live start
    finally:
        harness.close()


def test_the_kill_switch_env_var(monkeypatch, tmp_path):
    monkeypatch.setenv("ORGANIZER_SYNC_CATCH_UP", "false")
    assert load_settings(tmp_path / "none.yaml").organizer.sync.catch_up_enabled is False
    monkeypatch.delenv("ORGANIZER_SYNC_CATCH_UP")
    cfg = load_settings(tmp_path / "none.yaml").organizer.sync
    assert cfg.catch_up_enabled is True and cfg.catch_up_min_gap_minutes == 5
    assert cfg.catch_up_max_runs_per_day == 48 and cfg.catch_up_min_progress == 5


def test_a_longer_cooldown_postpones_the_one_shot_without_a_send(sched, db, T):
    s = sched.start()
    attempt(db, T)
    first = retry_at(db)
    s.reconcile()
    assert s.catch_up_at() == first + JITTER
    record_run(db, last_run(db), actor="test", retry_at=first + HOUR / 4)  # e.g. a probe hit a 429 meanwhile
    assert sched.fire() is None
    assert s.catch_up_at() == first + HOUR / 4 + JITTER and sched.sends == []
    assert sched.runner.db.scalar("SELECT COUNT(*) FROM jobs") == 0


def test_only_armed_before_the_first_eligible_interval_tick(sched, db, T):
    s = sched.start(first_run_delay=timedelta(minutes=20))
    attempt(db, T)  # cooldown ends after the first tick: that tick would only service the inbox
    tick = s._job_ts(SYNC_JOB_ID)
    assert retry_at(db) > tick
    d = s.reconcile()
    assert d.catch_up.tick == tick + HOUR and s.catch_up_at() == retry_at(db) + JITTER
    s.reschedule(30)  # the next eligible tick now comes before the catch-up
    assert s.last_decision.why == "interval_sooner" and s.catch_up_at() is None


def test_restart_before_and_after_the_cooldown(sched, db, T):
    attempt(db, T)
    end = retry_at(db)
    s = sched.start()
    assert s.catch_up_at() == end + JITTER and catch_up.load_row(db)["streak"] == 1
    s = sched.start()  # restart: same attempt, same time, the streak is not counted again
    assert s.catch_up_at() == end + JITTER and catch_up.load_row(db)["streak"] == 1
    T.now = end + 600
    s = sched.start()
    assert s.catch_up_at() == T() + JITTER and catch_up.load_row(db)["streak"] == 1
    s = sched.start(first_run_delay=timedelta(minutes=1))  # the first tick comes first: it does the work
    assert s.last_decision.why == "interval_sooner" and s.catch_up_at() is None
    assert sched.sends == []


def test_the_daily_cap_counts_started_sync_jobs(sched, db, T):
    def jobs(n, ago, kind="sync"):
        with db.tx() as c:
            for _ in range(n):
                c.execute("INSERT INTO jobs (id, kind, status, progress, created_at, started_at) "
                          "VALUES (?,?, 'succeeded', 1.0, ?, ?)", (new_id("job"), kind, _iso(T() - ago),
                                                                    _iso(T() - ago)))

    s = sched.start()
    attempt(db, T)
    jobs(30, HOUR)
    jobs(17, 2 * HOUR, kind="chatgpt_sync")
    jobs(20, 25 * HOUR)  # older than a day
    jobs(5, HOUR, kind="evaluation")
    assert s.reconcile().why == "catch_up" and s.catch_up_at() is not None
    jobs(1, 60, kind="chatgpt_sync")
    assert s.reconcile().why == "daily_cap" and s.catch_up_at() is None


def test_low_progress_backoff_and_reset(sched, db, T):
    s = sched.start()
    steps = []
    for _ in range(4):
        attempt(db, T, fetched=2)
        d = s.reconcile()
        s.reconcile()  # reconciling the same attempt again never counts it twice
        steps.append((catch_up.load_row(db)["streak"], None if d.catch_up is None else d.catch_up.gate - retry_at(db)))
        T.now = retry_at(db) + 120
    assert steps == [(1, 0.0), (2, 900.0), (3, 1800.0), (4, None)]
    assert s.last_decision.why == "low_progress" and s.catch_up_at() is None
    attempt(db, T, status="failed", code="rate_limited", requests=0, fetched=0)  # a refusal: not an attempt
    assert catch_up.load_row(db)["streak"] == 4 and s.reconcile().why == "low_progress"
    attempt(db, T, fetched=5)  # healthy progress, still rate-limited at the end
    d = s.reconcile()
    assert catch_up.load_row(db)["streak"] == 0 and d.catch_up is not None and d.catch_up.gate == retry_at(db)


def test_jitter_is_bounded_and_stable_per_attempt():
    values = {catch_up.default_jitter(f"2027-01-15T08:{m:02d}:00Z") for m in range(60)}
    assert all(30 <= v <= 120 for v in values) and len(values) > 10
    assert catch_up.default_jitter("a") == catch_up.default_jitter("a")


# --------------------------------------------------------------------------- dedupe


def test_the_one_shot_dedupes_into_a_queued_or_running_sync(sched, db, T):
    s = sched.start()
    attempt(db, T)
    s.reconcile()
    release = threading.Event()
    hourly = sched.runner.submit("sync", lambda _ctx: release.wait(10) and {"hourly": True}, dedupe=True)
    T.now = s.catch_up_at()
    assert s.dispatch_catch_up() == hourly
    release.set()
    assert sched.runner.wait(hourly)["result"] == {"hourly": True}
    assert sched.sends == []


def test_a_newer_manual_run_cancels_a_queued_catch_up(sched, db, T):
    s = sched.start()
    attempt(db, T)
    s.reconcile()
    release = threading.Event()
    blocker = sched.runner.submit("chatgpt_sync", lambda _ctx: release.wait(10) and {})
    T.now = s.catch_up_at()
    queued = s.dispatch_catch_up()
    assert queued != blocker
    attempt(db, T, status="succeeded", code=None, retry_in=0, fetched=40)  # Sync now landed meanwhile
    release.set()
    assert sched.runner.wait(queued)["result"] == {"skipped": "catch_up_not_due"}
    assert sched.sends == [] and s.catch_up_at() is None


def test_sync_now_reconciles_and_a_get_never_arms(live, T, monkeypatch):
    monkeypatch.setenv("ORGANIZER_CHATGPT_ACCESS_TOKEN", env_with()["ORGANIZER_CHATGPT_ACCESS_TOKEN"])
    fake = FakeChatGPT()
    with TestClient(create_app(live)) as api:
        app = api.app.state
        harness = Harness(app.db, live, T, fake, runner=app.runner)
        monkeypatch.setattr(chatgpt_sync, "run_live_sync",
                            functools.partial(chatgpt_sync.run_live_sync, **{k: v for k, v in
                                                                            harness.live_kwargs().items()
                                                                            if k != "env"}))
        s = harness.start()
        app.scheduler = s
        try:
            # A 429 stored by another process (the CLI): a GET reports it but never arms or sends.
            attempt(app.db, T)
            before = db_rows(app.db)
            st = api.get("/api/status").json()
            assert s.catch_up_at() is None and fake.requests == []
            assert st["scheduler"]["next_run_reason"] == "interval"
            assert st["live_sync"]["next_run"]["reason"] == "interval"
            assert _parse_iso(st["live_sync"]["next_run"]["at"]) >= retry_at(app.db)
            assert api.get("/api/chatgpt/status").json()["next_run"] == st["live_sync"]["next_run"]
            assert db_rows(app.db) == before  # sync_state (both rows) and jobs: untouched by the GETs

            # Sync now, after the cooldown, hits a 429: its job reconciles the one-shot.
            T.now = retry_at(app.db) + 600
            harness.rate_limit = ("get_conversation", 8)
            with monkeypatch.context() as m:
                m.setattr(routes_chatgpt, "_check_cooldown", lambda _db: None)  # it reads the real clock
                r = api.post("/api/chatgpt/sync", json={}, headers=H)
                assert r.status_code == 202
                job = app.runner.wait(r.json()["job_id"], 120)
            assert job["status"] == "succeeded" and last_run(app.db)["issue"]["code"] == "rate_limited"
            assert s.catch_up_at() == retry_at(app.db) + JITTER
            st = api.get("/api/status").json()
            # The cooldown outlasts the next tick: the scheduler's next job is that inbox-only tick, while the next
            # automatic live attempt is the catch-up.
            tick = s._job_ts(SYNC_JOB_ID)
            assert tick < retry_at(app.db)
            assert st["scheduler"]["next_run"] == _iso(tick) and st["scheduler"]["next_run_reason"] == "interval"
            assert st["live_sync"]["next_run"] == {"at": _iso(retry_at(app.db) + JITTER), "reason": "catch_up"}
            assert st["live_sync"]["backlog"] == state(app.db)["checkpoint"]["pending_details"] > 0
            assert s._sched.get_job(SYNC_FOLLOWUP_ID) is not None

            # A connection check just before the catch-up hits a 429: the probe's job moves the one-shot.
            first = retry_at(app.db)
            T.now = first + 10
            harness.heal()

            def every_request_429(op, req):
                harness._hook(op, req)
                fake.statuses[op] = (429, {"retry-after": "1800"}, b"{}")

            fake.on_request = every_request_429
            kw = {k: v for k, v in harness.live_kwargs().items() if k != "env"}
            with monkeypatch.context() as m:
                m.setattr(routes_chatgpt, "_check_cooldown", lambda _db: None)
                m.setattr(chatgpt_sync, "run_probe", functools.partial(chatgpt_sync.run_probe, **kw))
                r = api.post("/api/chatgpt/probe", json={"auth_mode": "bearer_only"}, headers=H)
                assert r.status_code == 202
                app.runner.wait(r.json()["job_id"], 120)
            assert retry_at(app.db) >= T() + 1800 > first
            assert s.catch_up_at() == retry_at(app.db) + JITTER
        finally:
            s.shutdown()
            app.scheduler = None


# --------------------------------------------------------------------------- after review: never a loop


def rate_limited_once(h: Harness, *, first_run_delay=timedelta(hours=1)) -> None:
    h.start(first_run_delay=first_run_delay)
    h.rate_limit = ("get_conversation", h.fake.count("get_conversation") + 8)
    h.tick()
    assert last_run(h.db)["issue"]["code"] == "rate_limited" and h.sched.catch_up_at() is not None
    h.heal()


def test_a_catch_up_that_crashes_after_its_listings_is_used_once(h, db, T, monkeypatch):
    rate_limited_once(h)
    before = last_run(db)["started_at"]

    def boom(*_a, **_k):
        raise RuntimeError("an unexpected local bug after the listings")

    monkeypatch.setattr(chatgpt_sync, "select_details", boom)
    mark = len(h.sends)
    res = h.fire()
    assert res["status"] == "failed" and len(h.sends) > mark  # it crawled the listings once
    assert last_run(db)["started_at"] == before  # the crash left no new summary
    assert h.sched.catch_up_at() is None and h.sched.last_decision.why == "already_dispatched"
    sent = len(h.sends)
    T.now += 600
    assert h.sched.reconcile().why == "already_dispatched" and h.sched.catch_up_at() is None
    h.start()  # a restart: still used
    assert h.sched.catch_up_at() is None and len(h.sends) == sent


def test_a_sync_job_that_raises_drops_the_pending_catch_up(h, db, T, monkeypatch):
    rate_limited_once(h)

    def boom(*_a, **_k):
        raise RuntimeError("an unexpected local bug in the inbox scan")

    monkeypatch.setattr(sync_mod, "inbox_candidates", boom)
    mark = len(h.sends)
    assert h.tick()["status"] == "failed"
    assert h.sched.catch_up_at() is None and h.sched.last_decision.why == "local_failure"
    assert len(h.sends) == mark


@pytest.mark.parametrize("contender", ["outbound_lock", "import_lock"])
def test_a_busy_catch_up_is_used_once(h, db, T, contender):
    from organizer.services import lazy

    rate_limited_once(h)
    if contender == "outbound_lock":  # e.g. a CLI `organizer sync` or a probe holds it
        held = chatgpt_sync.outbound_lock(h.settings)
    else:  # an inbox import in another process
        h.settings.inbox_dir.mkdir(parents=True, exist_ok=True)
        (h.settings.inbox_dir / "export.json").write_text("[]", encoding="utf-8")
        held = lazy("integrations.export_importer").import_lock(db)
    jobs, mark = sync_jobs(db), len(h.sends)
    with held:
        res = h.fire()
        if contender == "outbound_lock":
            assert res["result"]["live_sync"]["status"] == "busy"
        else:
            assert res["result"]["status"] == "busy" and res["result"]["live_sync"] is None
        assert h.sched.catch_up_at() is None and h.sched.last_decision.why == "already_dispatched"
        for _ in range(3):
            T.now += 120
            h.sched.reconcile()
            assert h.sched.catch_up_at() is None
    assert len(h.sends) == mark and sync_jobs(db) == jobs + 1


def test_a_catch_up_that_meets_another_process_draining_is_pushed_back_not_used_up(h, db, T, monkeypatch):
    """A CLI run stores its summary before draining its previews: a catch-up firing during that drain waits (at
    least 10 minutes each time, at most 3 times) instead of being spent on a `busy` refusal."""
    rate_limited_once(h, first_run_delay=timedelta(hours=6))  # a far interval tick: every deferral stays armable
    monkeypatch.setattr(chatgpt_sync, "active_live_run_id", lambda _db, now=None: "live_cli")
    jobs, mark = sync_jobs(db), len(h.sends)
    for n in range(1, catch_up.MAX_BUSY_DEFERRALS + 1):
        fired_at = h.sched.catch_up_at()
        assert h.fire()["result"] == {"skipped": "catch_up_busy"}
        assert catch_up.load_row(db)["busy_deferrals"] == n
        again = h.sched.catch_up_at()
        assert again is not None and again >= fired_at + catch_up.BUSY_DEFER_SECONDS
    assert len(h.sends) == mark and sync_jobs(db) == jobs + catch_up.MAX_BUSY_DEFERRALS
    res = h.fire()  # deferrals spent: this one is used, whatever it meets
    assert res["result"]["live_sync"] is not None and len(h.sends) > mark


def test_a_deferred_catch_up_never_passes_the_interval_tick(h, db, T, monkeypatch):
    rate_limited_once(h)  # the hourly tick is one hour out: the second deferral would land after it
    monkeypatch.setattr(chatgpt_sync, "active_live_run_id", lambda _db, now=None: "live_cli")
    for _ in range(2):
        assert h.fire()["result"] == {"skipped": "catch_up_busy"}
    assert h.fire()["result"] == {"skipped": "catch_up_busy"}
    assert h.sched.catch_up_at() is None and h.sched.last_decision.why == "interval_sooner"


def test_a_catch_up_after_a_drain_ends_runs_and_sends(h, db, T, monkeypatch):
    rate_limited_once(h)
    draining = {"on": True}
    monkeypatch.setattr(chatgpt_sync, "active_live_run_id",
                        lambda _db, now=None: "live_cli" if draining["on"] else None)
    mark = len(h.sends)
    assert h.fire()["result"] == {"skipped": "catch_up_busy"}
    draining["on"] = False
    res = h.fire()
    assert res["result"]["live_sync"] is not None and len(h.sends) > mark


def test_a_failed_attempt_never_resets_the_low_progress_streak(sched, db, T):
    s = sched.start()
    for _ in range(3):
        attempt(db, T, fetched=2)
        s.reconcile()
        T.now = retry_at(db) + 120
    assert catch_up.load_row(db)["streak"] == 3
    attempt(db, T, status="failed", code="coverage_unverified", fetched=0, retry_in=0)
    s.reconcile()
    assert catch_up.load_row(db)["streak"] == 3
    attempt(db, T, status="failed", code="transport_error", requests=3, fetched=0, retry_in=0)
    s.reconcile()
    assert catch_up.load_row(db)["streak"] == 4  # an error stop counts as low progress
    T.now += HOUR
    attempt(db, T, fetched=2)
    assert s.reconcile().why == "low_progress" and s.catch_up_at() is None
    # A landed attempt that leaves nothing to catch up on resets it.
    attempt(db, T, status="succeeded", code=None, import_id="imp_done", pending=0, fetched=2, retry_in=0)
    s.reconcile()
    assert catch_up.load_row(db)["streak"] == 0 and sched.sends == []


@pytest.mark.parametrize(("failure", "code"), [("5xx", "upstream_error"), ("transport", "transport_error")])
def test_an_error_stop_after_progress_waits_15_minutes_and_ends(h, db, T, failure, code):
    h.start(first_run_delay=timedelta(hours=12))
    h.fail_from = ("get_conversation", h.fake.count("get_conversation") + 7, failure)
    h.tick()
    s = last_run(db)
    assert s["issue"]["code"] == code and s["details_fetched"] >= 5 and s["import_id"]
    assert state(db)["checkpoint"]["pending_details"] > 0 and state(db).get("retry_at") is None
    starts, gaps = [], []
    for _ in range(6):
        at = h.sched.catch_up_at()
        if at is None:
            break
        end = finished(db)
        gaps.append(at - end)
        h.heal()
        h.fail_from = ("get_conversation", h.fake.count("get_conversation") + 7, failure)
        mark = len(h.sends)
        h.fire()
        assert last_run(db)["issue"]["code"] == code
        starts.append(min(t for _, t in h.sends[mark:]))
        assert starts[-1] >= end + catch_up.DEFAULT_COOLDOWN_SECONDS
    assert gaps == [900 + JITTER, 1800 + JITTER, 2700 + JITTER]
    assert h.sched.last_decision.why == "low_progress" and h.sched.catch_up_at() is None


def test_the_daily_cap_with_real_sends_and_the_running_job_not_counting_itself(h, db, T):
    h.settings.organizer.sync.catch_up_max_runs_per_day = 3
    rate_limited_once(h, first_run_delay=timedelta(hours=12))
    crawls = [h.sends[-1][1]]
    for _ in range(4):
        if h.sched.catch_up_at() is None:
            break
        h.rate_limit = ("get_conversation", h.fake.count("get_conversation") + 7)  # healthy: 6 details each
        mark = len(h.sends)
        res = h.fire()
        assert res["result"] != {"skipped": "catch_up_not_due"}  # the third job, at 2 of 3, runs
        assert len(h.sends) > mark and last_run(db)["issue"]["code"] == "rate_limited"
        crawls.append(h.sends[-1][1])
        h.heal()
    assert len(crawls) == 3 and sync_jobs(db) == 3
    assert h.sched.last_decision.why == "daily_cap" and h.sched.catch_up_at() is None


def test_the_low_progress_backoff_with_real_sends(h, db, T):
    rate_limited_once(h, first_run_delay=timedelta(hours=12))
    h.rate_limit = None
    firsts = []
    for _ in range(5):
        at = h.sched.catch_up_at()
        if at is None:
            break
        cooldown = retry_at(db)
        h.rate_limit = ("get_conversation", h.fake.count("get_conversation") + 2)  # one detail, then 429
        mark = len(h.sends)
        h.fire()
        firsts.append(min(t for _, t in h.sends[mark:]) - cooldown)
        h.heal()
    # The first attempt (the tick) fetched 7: healthy. Then 1 each: streak 1, 2, 3, then hourly only.
    assert [round(f) for f in firsts] == [JITTER, JITTER, 900 + JITTER, 1800 + JITTER]
    assert h.sched.last_decision.why == "low_progress" and h.sched.catch_up_at() is None


def test_a_backlog_that_does_not_shrink_never_chains(sched, db, T):
    s = sched.start()
    kw = {"code": "coverage_unverified", "retry_in": 0, "fetched": 40}
    attempt(db, T, import_id="imp_a", pending=12, **kw)
    assert s.reconcile().why == "catch_up"
    attempt(db, T, import_id="imp_b", pending=12, **kw)
    assert s.reconcile().why == "backlog_not_shrinking" and s.catch_up_at() is None
    attempt(db, T, import_id="imp_c", pending=15, **kw)
    assert s.reconcile().why == "backlog_not_shrinking"
    attempt(db, T, import_id="imp_d", pending=9, **kw)
    assert s.reconcile().why == "catch_up" and s.catch_up_at() is not None
    # A 429 or a used-up budget that landed a checkpoint chains only while that backlog shrinks too.
    attempt(db, T, import_id="imp_e", pending=9, retry_in=1800, fetched=40)
    assert s.reconcile().why == "backlog_not_shrinking" and s.catch_up_at() is None
    T.now = retry_at(db) + 120
    attempt(db, T, import_id="imp_f", pending=9, code="budget_exhausted", retry_in=0, fetched=40)
    assert s.reconcile().why == "backlog_not_shrinking"
    attempt(db, T, import_id="imp_g", pending=4, retry_in=1800, fetched=40)
    assert s.reconcile().why == "catch_up"
    # A 429 before anything landed keeps its single retry.
    T.now = retry_at(db) + 120
    attempt(db, T, status="failed", retry_in=1800, fetched=0)
    assert s.reconcile().why == "catch_up"
    assert sched.sends == []


def test_a_budget_stop_that_cannot_shrink_the_backlog_chains_once_with_real_sends(h, db, T):
    """Listings without an update time are selected again every run: the budget re-reads them and the backlog never
    falls. Only the first budget stop chains; after that the hourly tick alone runs."""
    for c in h.fake.convs.values():
        c["update_time"] = None
    h.settings.live_sync.max_requests_per_run = 30
    h.start()
    h.tick()
    assert last_run(db)["issue"]["code"] == "budget_exhausted"
    first = state(db)["checkpoint"]["pending_details"]
    assert first > 0 and h.sched.catch_up_at() is not None
    h.fire()
    assert last_run(db)["issue"]["code"] == "budget_exhausted"
    assert state(db)["checkpoint"]["pending_details"] >= first
    assert h.sched.catch_up_at() is None and h.sched.last_decision.why == "backlog_not_shrinking"
    assert sync_jobs(db) == 2


def test_a_failed_attempt_that_fetched_details_never_resets_the_streak(sched, db, T):
    s = sched.start()
    for _ in range(3):
        attempt(db, T, fetched=2)
        s.reconcile()
        T.now = retry_at(db) + 120
    assert catch_up.load_row(db)["streak"] == 3
    attempt(db, T, status="failed", code="import_failed", fetched=40, retry_in=0)
    s.reconcile()
    assert catch_up.load_row(db)["streak"] == 3
    attempt(db, T, status="failed", code="rate_limited", fetched=40)
    s.reconcile()
    assert catch_up.load_row(db)["streak"] == 4
    assert sched.sends == []


def test_a_refusal_that_sent_nothing_neither_re_arms_nor_gets_its_own_catch_up(sched, db, T):
    s = sched.start()
    attempt(db, T)
    sending = last_run(db)["started_at"]
    s.reconcile()
    assert s.catch_up_at() is not None
    catch_up.mark_dispatched(db, sending)  # its catch-up ran (and, say, lost to a busy lock)
    T.now += 60
    attempt(db, T, status="failed", requests=0, fetched=0)  # a CLI refusal during the cooldown
    assert s.reconcile().why == "already_dispatched" and s.catch_up_at() is None
    # A suppressed attempt stays suppressed behind a refusal too.
    T.now = retry_at(db) + 120
    attempt(db, T)
    s.reconcile(failed=True)
    T.now += 60
    attempt(db, T, status="failed", requests=0, fetched=0)
    assert s.reconcile().why == "local_failure" and s.catch_up_at() is None
    assert sched.sends == []


def test_an_interval_tick_merged_into_a_stale_catch_up_keeps_its_inbox_scan(sched, db, T):
    s = sched.start()
    attempt(db, T)
    s.reconcile()
    release = threading.Event()
    blocker = sched.runner.submit("chatgpt_sync", lambda _ctx: release.wait(10) and {})
    T.now = s.catch_up_at()
    queued = s.dispatch_catch_up()
    assert s.enqueue_sync() == queued  # the hourly tick merged into it
    attempt(db, T, status="succeeded", code=None, retry_in=0, fetched=40)  # Sync now landed meanwhile
    release.set()
    sched.runner.wait(blocker)
    res = sched.runner.wait(queued)["result"]
    assert "files_seen" in res and res["live_sync"] == {"skipped": "min_gap"}
    assert sched.sends == [] and s.catch_up_at() is None


def test_a_refusal_that_sent_nothing_does_not_start_the_min_gap(h, db, T):
    h.settings.live_sync.max_requests_per_run = 30
    h.start()
    h.tick()
    assert last_run(db)["issue"]["code"] == "budget_exhausted"
    T.now = finished(db) + GAP + 10
    refusal = chatgpt_sync.summary(_iso(T()), "failed", issue=chatgpt_sync._issue("not_configured"))
    record_run(db, refusal, actor="test")
    T.now += 30
    mark = len(h.sends)
    assert "status" in h.tick()["result"]["live_sync"] and len(h.sends) > mark


def test_sync_now_and_the_cli_bypass_the_min_gap(h, db, T):
    from organizer.cli import ACTOR

    h.settings.live_sync.max_requests_per_run = 30
    h.start()
    h.tick()
    T.now = finished(db) + 60
    mark = len(h.sends)
    assert h.tick()["result"]["live_sync"] == {"skipped": "min_gap"} and len(h.sends) == mark
    res = sync_mod.run_sync(db, h.settings, actor=ACTOR, min_file_age=0, live_kwargs=h.live_kwargs())
    assert res["live_sync"]["status"] in ("succeeded", "partial") and len(h.sends) > mark
    T.now = finished(db) + 60
    mark = len(h.sends)
    res = chatgpt_sync.run_live_ingest(db, h.settings, actor="admin", **h.live_kwargs())
    assert res["live_sync"]["status"] in ("succeeded", "partial") and len(h.sends) > mark


def test_a_real_scheduler_fires_the_one_shot_and_reconciles(db, live):
    """The real BackgroundScheduler on the real clock, with a short DateTrigger."""
    live.organizer.sync.catch_up_min_gap_minutes = 0
    live.live_sync.min_interval_seconds = 0
    live.live_sync.detail_min_interval_seconds = 0
    fake, env, sends = FakeChatGPT(), env_with(), []
    fake.on_request = lambda op, _req: sends.append((op, time.time()))
    runner = JobRunner(db)
    s = SyncScheduler(db, runner, lambda: live, env=env, jitter=lambda _a: 1.0,
                      sync_kwargs={"min_file_age": 0, "live_kwargs": {"transport": fake.transport(), "env": env}})
    run = chatgpt_sync.summary(_iso(time.time() - 60), "partial", requests=10, details_fetched=2,
                               issue=chatgpt_sync._issue("rate_limited"))
    record_run(db, run, actor="test", retry_at=time.time() + 1.0)  # stored by another process
    t0 = time.time()
    s.start(first_run_delay=timedelta(hours=1))
    try:
        at = s.catch_up_at()
        assert at is not None and 1.0 <= at - t0 <= 4.0, s.last_decision
        deadline, job = time.time() + 60, None
        while time.time() < deadline:
            row = db.one("SELECT id, status FROM jobs WHERE kind = 'sync' ORDER BY created_at DESC LIMIT 1")
            if row is not None and row["status"] in ("succeeded", "failed"):
                job = runner.get(row["id"])
                break
            time.sleep(0.05)
        assert job is not None and job["status"] == "succeeded", job
        assert job["result"]["live_sync"]["status"] == "succeeded"
        assert sends and sends[0][1] >= at - DUE_TOLERANCE_SECONDS
        assert s.catch_up_at() is None and s.last_decision.why == "no_trigger"
        assert s._sched.get_job(SYNC_FOLLOWUP_ID) is None
    finally:
        s.shutdown()
        runner.stop()
