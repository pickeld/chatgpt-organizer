"""APScheduler wiring: a periodic incremental sync, queued through the job runner (never run inline)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from ..config import Settings
from ..storage.db import Database

if TYPE_CHECKING:
    from ..api.jobs import JobContext, JobRunner

log = logging.getLogger(__name__)
SYNC_JOB_ID = "organizer-sync"


class SyncScheduler:
    """Interval job that enqueues a `sync` job (deduplicated: at most one queued or running)."""

    def __init__(self, db: Database, runner: JobRunner, get_settings: Callable[[], Settings]):
        self.db = db
        self.runner = runner
        self.get_settings = get_settings
        self._sched: BackgroundScheduler | None = None
        self.last_enqueued_at: str | None = None

    @property
    def interval_minutes(self) -> int:
        return int(self.get_settings().organizer.sync.interval_minutes)

    def start(self, *, first_run_delay: timedelta = timedelta(minutes=1)) -> None:
        if self._sched is not None:
            return
        sched = BackgroundScheduler(timezone=UTC, job_defaults={"coalesce": True, "max_instances": 1,
                                                                "misfire_grace_time": 300})
        sched.add_job(self.enqueue_sync, IntervalTrigger(minutes=self.interval_minutes), id=SYNC_JOB_ID,
                      replace_existing=True, next_run_time=datetime.now(UTC) + first_run_delay)
        sched.start()
        self._sched = sched
        log.info("scheduler started", extra={"interval_minutes": self.interval_minutes})

    def shutdown(self) -> None:
        if self._sched is not None:
            self._sched.shutdown(wait=False)
            self._sched = None

    def reschedule(self, minutes: int) -> None:
        if self._sched is not None:
            self._sched.reschedule_job(SYNC_JOB_ID, trigger=IntervalTrigger(minutes=minutes))
            log.info("scheduler rescheduled", extra={"interval_minutes": minutes})

    def enqueue_sync(self) -> str:
        from ..discovery.sync import run_sync

        db, get_settings = self.db, self.get_settings

        def job(ctx: JobContext) -> dict[str, Any]:
            return run_sync(db, get_settings(), actor="scheduler", progress=ctx.progress, on_stage=ctx.set_stage,
                            job_id=ctx.job_id, job_kind="sync")

        job_id = self.runner.submit("sync", job, dedupe=True)
        self.last_enqueued_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        return job_id

    def next_run(self) -> str | None:
        if self._sched is None:
            return None
        j = self._sched.get_job(SYNC_JOB_ID)
        if j is None or j.next_run_time is None:
            return None
        return j.next_run_time.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

    def info(self) -> dict[str, Any]:
        from ..services import last_job_run

        return {
            "enabled": self._sched is not None,
            "interval_minutes": self.interval_minutes,
            "next_run": self.next_run(),
            "last_run": last_job_run(self.db, "sync"),
        }
