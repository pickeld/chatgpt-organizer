"""Background job runner: one worker thread draining a FIFO queue; state persisted in the `jobs` table.

One worker means only one pipeline-type job (import, pipeline, sync, evaluation) runs at a time; the others wait
in the queue. A failing job is recorded as `failed` and the worker keeps going. On the first start, jobs left
`running` or `queued` by a previous process are marked failed (interrupted), imports it left `running` are marked
failed, and uploaded exports no job will read any more are deleted.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..services import job_dict
from ..storage.db import Database, dumps, new_id, utcnow

log = logging.getLogger(__name__)

JobFn = Callable[["JobContext"], dict[str, Any] | None]
_STOP = object()


class JobContext:
    """Handed to a job function: progress reporting (throttled DB writes) and the job id."""

    _MIN_INTERVAL = 0.5

    def __init__(self, db: Database, job_id: str):
        self.db = db
        self.job_id = job_id
        self._last = 0.0
        self._stage: str | None = None
        self._stage_changed = False

    def set_stage(self, stage: str) -> None:
        self._stage = stage
        self._stage_changed = True  # the next progress message describes the new stage: never throttle it
        self._write(None, None, force=True)

    def progress(self, fraction: float, message: str = "") -> None:
        """`Callable[[float, str], None]`: the progress contract every module accepts."""
        force = fraction >= 1.0 or self._stage_changed
        self._stage_changed = False
        self._write(max(0.0, min(1.0, float(fraction))), message[:500] if message else None, force=force)

    def _write(self, fraction: float | None, message: str | None, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last < self._MIN_INTERVAL:
            return
        self._last = now
        sets, params = ["stage = COALESCE(?, stage)"], [self._stage]
        if fraction is not None:
            sets.append("progress = ?")
            params.append(fraction)  # type: ignore[arg-type]
        if message is not None:
            sets.append("message = ?")
            params.append(message)
        try:
            with self.db.tx() as c:
                c.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id = ?", (*params, self.job_id))  # noqa: S608
        except Exception:  # noqa: BLE001 - progress is best effort
            log.debug("job progress write failed", exc_info=True)


@dataclass
class _Queued:
    job_id: str
    kind: str
    fn: JobFn


class JobRunner:
    def __init__(self, db: Database, *, uploads_dir: Path | None = None):
        self.db = db
        self.uploads_dir = uploads_dir
        self._q: queue.Queue[Any] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._current: str | None = None
        self._own: set[str] = set()  # jobs this runner created: never "stale"
        self._keys: dict[str, str] = {}  # queued/running job id -> dedupe key
        self._recovered = False
        self._created = time.time()

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            if not self._recovered:  # once: a lazy (re)start must not touch jobs this process queued
                self._recovered = True
                self.recover_stale()
            self._thread = threading.Thread(target=self._loop, name="organizer-jobs", daemon=True)
            self._thread.start()

    def recover_stale(self) -> int:
        """Clean up after a previous process; returns how many jobs were marked failed.

        Jobs it left running/queued are marked failed (they cannot resume); jobs this runner created are left
        alone. Imports it left `running` are marked failed, and uploads older than this runner are deleted: no
        job of this process uses them and a job of the previous one can never run.
        """
        own = sorted(self._own)
        marks = ",".join("?" * len(own))
        with self.db.tx() as c:
            cur = c.execute(
                "UPDATE jobs SET status = 'failed', finished_at = ?, error = COALESCE(error, ?) "  # noqa: S608
                f"WHERE status IN ('running', 'queued'){f' AND id NOT IN ({marks})' if own else ''}",
                (utcnow(), "interrupted: the server stopped before the job finished", *own),
            )
            n = cur.rowcount
        if n:
            log.warning("marked interrupted jobs as failed", extra={"count": n})
        try:
            from ..integrations.export_importer import recover_interrupted_imports

            if imports := recover_interrupted_imports(self.db):
                log.warning("marked interrupted imports as failed", extra={"count": imports})
        except ImportError:
            pass
        if self.uploads_dir is not None:
            from .uploads import sweep_uploads

            if removed := sweep_uploads(self.uploads_dir, older_than=self._created):
                log.warning("deleted leftover uploads", extra={"count": removed})
        return n

    def stop(self, timeout: float = 10.0) -> None:
        t = self._thread
        if t is None:
            return
        self._q.put(_STOP)
        t.join(timeout)
        if t.is_alive():
            # Still busy with a long job: keep the handle so a later submit() does not start a second worker
            # next to it (one job at a time). It exits after the job, at the stop marker.
            log.warning("job worker still running after stop timeout")
            return
        self._thread = None

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # -- api ----------------------------------------------------------------
    def submit(self, kind: str, fn: JobFn, *, dedupe: bool = False, dedupe_key: str | None = None,
               message: str = "queued") -> str:
        """Queue a job; returns its id. With `dedupe`, an already queued/running job of `kind` with the same
        `dedupe_key` (e.g. the probe's auth mode) is reused."""
        with self._lock:
            if dedupe:
                for row in self.db.query(
                        "SELECT id FROM jobs WHERE kind = ? AND status IN ('queued', 'running') "
                        "ORDER BY created_at", (kind,)):
                    if self._keys.get(row["id"]) == dedupe_key:
                        return str(row["id"])
            job_id = new_id("job")
            self._own.add(job_id)
            if dedupe_key is not None:
                self._keys[job_id] = dedupe_key
            with self.db.tx() as c:
                c.execute("INSERT INTO jobs (id, kind, status, progress, message, created_at) "
                          "VALUES (?,?,?,?,?,?)", (job_id, kind, "queued", 0.0, message, utcnow()))
            self._q.put(_Queued(job_id, kind, fn))
        if not self.running:
            self.start()
        return job_id

    def get(self, job_id: str) -> dict[str, Any] | None:
        r = self.db.one("SELECT * FROM jobs WHERE id = ?", (job_id,))
        return None if r is None else job_dict(r)

    def wait(self, job_id: str, timeout: float = 30.0) -> dict[str, Any]:
        """Block until the job finishes (tests and the CLI)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            j = self.get(job_id)
            if j and j["status"] in ("succeeded", "failed"):
                return j
            time.sleep(0.05)
        raise TimeoutError(f"job {job_id} did not finish within {timeout}s")

    @property
    def current_job(self) -> str | None:
        return self._current

    # -- worker -------------------------------------------------------------
    def _loop(self) -> None:
        while True:
            item = self._q.get()
            if item is _STOP:
                return
            self._run(item)

    def _run(self, item: _Queued) -> None:
        self._current = item.job_id
        ctx = JobContext(self.db, item.job_id)
        started = time.monotonic()
        try:
            with self.db.tx() as c:
                c.execute("UPDATE jobs SET status = 'running', started_at = ?, message = ? WHERE id = ?",
                          (utcnow(), "running", item.job_id))
            log.info("job started", extra={"job_id": item.job_id, "kind": item.kind})
            result = item.fn(ctx) or {}
            with self.db.tx() as c:
                c.execute("UPDATE jobs SET status = 'succeeded', progress = 1.0, finished_at = ?, message = ?, "
                          "result = ?, error = NULL WHERE id = ?", (utcnow(), "done", dumps(result), item.job_id))
            log.info("job succeeded", extra={"job_id": item.job_id, "kind": item.kind,
                                             "seconds": round(time.monotonic() - started, 2)})
        except BaseException as e:  # noqa: BLE001 - the worker must survive every job failure
            err = f"{type(e).__name__}: {str(e)[:1000]}"
            partial = getattr(e, "partial", None)
            try:
                with self.db.tx() as c:
                    c.execute("UPDATE jobs SET status = 'failed', finished_at = ?, error = ?, message = ?, "
                              "result = COALESCE(?, result) WHERE id = ?",
                              (utcnow(), err, "failed", dumps({"partial": partial}) if partial else None,
                               item.job_id))
            except Exception:  # noqa: BLE001
                log.exception("could not record job failure")
            log.error("job failed", extra={"job_id": item.job_id, "kind": item.kind, "error_type": type(e).__name__})
            if isinstance(e, KeyboardInterrupt | SystemExit):
                raise
        finally:
            self._current = None
            with self._lock:
                self._keys.pop(item.job_id, None)
