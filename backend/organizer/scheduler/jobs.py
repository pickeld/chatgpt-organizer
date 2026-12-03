"""APScheduler wiring: a periodic incremental sync, queued through the job runner (never run inline), plus a
one-shot live catch-up (`scheduler/catch_up.py`) that never moves the interval grid.

The one-shot is reconciled from persisted state at `start`, at `reschedule`, after every sync job (scheduled,
catch-up, or `Sync now` through `track`) and after a probe. When it fires it is checked again, and once more when
its queued job starts: a newer manual run, a longer cooldown or a pause can cancel or postpone it. It is queued as
a deduplicated `sync` job like the interval tick, so at most one sync is queued or running. A catch-up job that
runs marks its attempt dispatched first, so it is used once whatever the run does; an interval tick merged into a
catch-up job that is no longer due still gets its plain sync.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from ..config import Settings
from ..storage.db import Database
from . import catch_up

if TYPE_CHECKING:
    from ..api.jobs import JobContext, JobRunner

log = logging.getLogger(__name__)
SYNC_JOB_ID = "organizer-sync"
SYNC_FOLLOWUP_ID = "organizer-sync-catch-up"
DUE_TOLERANCE_SECONDS = 1.0  # a one-shot fired this early still counts as due


def _dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, UTC)


def _iso(ts: float) -> str:
    return _dt(ts).isoformat(timespec="seconds").replace("+00:00", "Z")


def _failed_locally(result: Any) -> bool:
    """A job body that returned with a local pipeline failure (`run_live_ingest` keeps the import and says so)."""
    return isinstance(result, dict) and isinstance(result.get("pipeline"), dict) and "error" in result["pipeline"]


class SyncScheduler:
    """Interval job that enqueues a `sync` job (deduplicated: at most one queued or running), and the catch-up.

    `now`, `env`, `jitter` and `sync_kwargs` (extra `run_sync` arguments) exist for tests.
    """

    def __init__(self, db: Database, runner: JobRunner, get_settings: Callable[[], Settings], *,
                 now: Callable[[], float] | None = None, env: Any = None,
                 jitter: Callable[[str], float] | None = None, sync_kwargs: dict[str, Any] | None = None):
        self.db = db
        self.runner = runner
        self.get_settings = get_settings
        self._sched: BackgroundScheduler | None = None
        self.last_enqueued_at: str | None = None
        self.last_decision: catch_up.Decision | None = None
        self._now = now or time.time
        self._env = env
        self._jitter = jitter or catch_up.default_jitter
        self._sync_kwargs = dict(sync_kwargs or {})
        self._lock = threading.RLock()  # one reconcile / dispatch at a time
        self._armed_attempt: str | None = None
        self._catch_up_jobs: dict[str, bool] = {}  # queued catch-up job id -> an interval tick merged into it

    @property
    def interval_minutes(self) -> int:
        return int(self.get_settings().organizer.sync.interval_minutes)

    @property
    def active(self) -> bool:
        return self._sched is not None

    def start(self, *, first_run_delay: timedelta = timedelta(minutes=1)) -> None:
        if self._sched is not None:
            return
        sched = BackgroundScheduler(timezone=UTC, job_defaults={"coalesce": True, "max_instances": 1,
                                                                "misfire_grace_time": 300})
        sched.add_job(self.enqueue_sync, self._interval(self.interval_minutes), id=SYNC_JOB_ID,
                      replace_existing=True, next_run_time=_dt(self._now()) + first_run_delay)
        sched.start()
        self._sched = sched
        log.info("scheduler started", extra={"interval_minutes": self.interval_minutes})
        self.reconcile_safely()

    def shutdown(self) -> None:
        if self._sched is not None:
            self._sched.shutdown(wait=False)
            self._sched = None
            self._armed_attempt = None

    def reschedule(self, minutes: int) -> None:
        if self._sched is not None:
            self._sched.reschedule_job(SYNC_JOB_ID, trigger=self._interval(minutes))
            log.info("scheduler rescheduled", extra={"interval_minutes": minutes})
            self.reconcile_safely()

    def _interval(self, minutes: int) -> IntervalTrigger:
        return IntervalTrigger(minutes=minutes, start_date=_dt(self._now()) + timedelta(minutes=minutes))

    # -- jobs ------------------------------------------------------------------
    def enqueue_sync(self) -> str:
        return self._submit(catch_up_run=False)

    def _submit(self, *, catch_up_run: bool) -> str:
        from ..discovery.sync import run_sync

        db, get_settings, extra = self.db, self.get_settings, self._sync_kwargs

        def body(ctx: JobContext) -> dict[str, Any]:
            if catch_up_run:
                from ..discovery.chatgpt_sync import active_live_run_id

                with self._lock:
                    merged = self._catch_up_jobs.pop(ctx.job_id, False)
                    cu = self._due(exclude_job=ctx.job_id)
                    deferred = (cu is not None and not merged and active_live_run_id(db, now=self._now()) is not None
                                and catch_up.defer_busy(db, get_settings(), cu.attempt, now=self._now()))
                    if cu is not None and not deferred:
                        catch_up.mark_dispatched(db, cu.attempt)  # single use, even if this run crashes or is busy
                if deferred:
                    return {"skipped": "catch_up_busy"}  # another process's run is still draining: re-armed later
                if cu is None and not merged:
                    return {"skipped": "catch_up_not_due"}  # a newer run, a longer cooldown or a pause since it fired
            return run_sync(db, get_settings(), actor="scheduler", progress=ctx.progress, on_stage=ctx.set_stage,
                            job_id=ctx.job_id, job_kind="sync", **extra)

        def job(ctx: JobContext) -> dict[str, Any] | None:
            try:
                return self.track(lambda: body(ctx))
            finally:
                with self._lock:
                    self._catch_up_jobs.pop(ctx.job_id, None)

        with self._lock:
            job_id = self.runner.submit("sync", job, dedupe=True)
            if catch_up_run:
                self._catch_up_jobs.setdefault(job_id, False)
            elif job_id in self._catch_up_jobs:
                self._catch_up_jobs[job_id] = True  # an interval tick merged into a queued catch-up: keep its scan
        self.last_enqueued_at = _iso(self._now())
        return job_id

    def track(self, fn: Callable[[], dict[str, Any] | None]) -> dict[str, Any] | None:
        """Run a sync job body, then reconcile the catch-up. A local failure (an exception, or a pipeline error
        behind a kept import) means the latest live attempt never chains. Reconciling never masks the body's
        result or exception."""
        failed = True
        try:
            result = fn()
            failed = _failed_locally(result)
            return result
        finally:
            self.reconcile_safely(failed=failed)

    # -- catch-up --------------------------------------------------------------
    def _decide(self, *, exclude_job: str | None = None) -> catch_up.Decision:
        settings = self.get_settings()
        configured = False
        if settings.live_sync.enabled:
            from ..integrations.chatgpt_auth import load_credentials

            configured = load_credentials(self._env).configured(settings.live_sync.auth_mode)
        return catch_up.plan(self.db, settings, now=self._now(), configured=configured, scheduler_active=self.active,
                             first_tick=self.first_tick, jitter=self._jitter, exclude_job=exclude_job)

    def _due(self, *, exclude_job: str) -> catch_up.CatchUp | None:
        cu = self._decide(exclude_job=exclude_job).catch_up
        return cu if cu is not None and cu.gate <= self._now() + DUE_TOLERANCE_SECONDS else None

    def reconcile(self, *, failed: bool = False) -> catch_up.Decision | None:
        """Count the latest attempt once, then arm, move or drop the one-shot to match the persisted state."""
        with self._lock:
            if self._sched is None:
                return None
            catch_up.note_attempt(self.db, self.get_settings(), failed=failed)
            decision = self._decide()
            self._arm(decision)
            self.last_decision = decision
            return decision

    def reconcile_safely(self, *, failed: bool = False) -> None:
        """`reconcile` for completion hooks (sync jobs, the probe): never raises."""
        try:
            self.reconcile(failed=failed)
        except Exception as e:  # noqa: BLE001 - scheduling must never mask a sync result or stop the server
            log.error("catch-up reconcile failed", extra={"error_type": type(e).__name__})

    def _arm(self, decision: catch_up.Decision) -> None:
        assert self._sched is not None
        cu = decision.catch_up
        current = self.catch_up_at()
        if cu is None or not cu.armable:
            if current is not None:
                try:
                    self._sched.remove_job(SYNC_FOLLOWUP_ID)
                except JobLookupError:
                    pass
                log.info("catch-up dropped", extra={"why": decision.why})
            self._armed_attempt = None
            return
        if current is not None and self._armed_attempt == cu.attempt and current >= cu.gate \
                and (cu.tick is None or current < cu.tick):
            return  # the same attempt reconciled again: keep its time
        self._sched.add_job(self.dispatch_catch_up, DateTrigger(run_date=_dt(cu.at)), id=SYNC_FOLLOWUP_ID,
                            replace_existing=True)
        self._armed_attempt = cu.attempt
        log.info("catch-up armed", extra={"at": _iso(cu.at), "trigger": cu.trigger})

    def dispatch_catch_up(self) -> str | None:
        """The one-shot fired: check again, then queue a deduplicated `sync` job, or re-arm for later."""
        try:
            with self._lock:
                self._armed_attempt = None
                decision = self._decide()
                cu = decision.catch_up
                if cu is None:
                    log.info("catch-up dropped", extra={"why": decision.why})
                    self.last_decision = decision
                    return None
                if cu.gate > self._now() + DUE_TOLERANCE_SECONDS:
                    self._arm(decision)  # e.g. a longer cooldown since it was armed
                    self.last_decision = decision
                    return None
            return self._submit(catch_up_run=True)
        except Exception as e:  # noqa: BLE001 - a failed dispatch leaves the next interval tick in charge
            log.error("catch-up dispatch failed", extra={"error_type": type(e).__name__})
            return None

    # -- schedule reads (never arm anything) -----------------------------------
    def _job_ts(self, job_id: str) -> float | None:
        if self._sched is None:
            return None
        j = self._sched.get_job(job_id)
        if j is None or j.next_run_time is None:
            return None
        return j.next_run_time.timestamp()

    def catch_up_at(self) -> float | None:
        return self._job_ts(SYNC_FOLLOWUP_ID)

    def first_tick(self, ts: float) -> float | None:
        """The first interval tick at or after `ts`, on the armed grid."""
        nxt = self._job_ts(SYNC_JOB_ID)
        if nxt is None or self._sched is None:
            return None
        if ts <= nxt:
            return nxt
        j = self._sched.get_job(SYNC_JOB_ID)
        step = float(getattr(j.trigger, "interval_length", 0) or self.interval_minutes * 60)
        return nxt + math.ceil((ts - nxt) / step) * step

    def _next(self) -> tuple[float, str] | None:
        options = [(t, reason) for t, reason in ((self._job_ts(SYNC_JOB_ID), "interval"),
                                                 (self.catch_up_at(), "catch_up")) if t is not None]
        return min(options) if options else None

    def next_run(self) -> str | None:
        nxt = self._next()
        return None if nxt is None else _iso(nxt[0])

    def info(self) -> dict[str, Any]:
        from ..services import last_job_run

        nxt = self._next()
        return {
            "enabled": self._sched is not None,
            "interval_minutes": self.interval_minutes,
            "next_run": None if nxt is None else _iso(nxt[0]),
            "next_run_reason": None if nxt is None else nxt[1],
            "last_run": last_job_run(self.db, "sync"),
        }
