"""Live sync previews: classify each committed batch on one run-scoped helper thread.

The live sync's reader loop hands over the conversation ids a write batch accepted, after that batch committed.
The worker processes batches in order with `pipeline.run_live_batch` (analyze -> embed -> classify on those ids
only) on its own thread, SQLite connection and event loop, reusing the process's cached embedder. Its queue holds
ids and run metadata only. Completions (ids that got a new preview result, or a sanitized error type) go back to
the reader loop, which alone updates the run's progress marker; the worker never touches job progress or stages.

A batch that cannot get the pipeline guard in time, or fails, is reported as a preview failure: the live sync
continues, and the ordinary pass after the import classifies those conversations anyway.
"""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from ..config import Settings
from ..storage.db import Database

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BatchDone:
    """One finished batch: `classified` ids got a new preview result; `error` is an error type name, never text."""

    seq: int
    classified: tuple[str, ...] = ()
    error: str | None = None
    skipped: bool = False  # dropped unprocessed (a cancelled drain)


class PreviewWorker:
    """The run's helper thread. Call `submit` from the reader loop, `completions` to collect results, then `close`
    and `join` (or `cancel` to drop batches not started yet)."""

    def __init__(self, db: Database, settings: Settings, *, live_run_id: str, max_batches: int,
                 run_batch: Callable[..., dict[str, Any]] | None = None):
        self.db, self.settings, self.live_run_id = db, settings, live_run_id
        self._run_batch = run_batch
        self._queue: queue.Queue[tuple[int, tuple[str, ...], str | None] | None] = queue.Queue(
            maxsize=max(1, max_batches) + 1)  # +1: room for the closing sentinel
        self._done: queue.Queue[BatchDone] = queue.Queue()
        self._cancel = threading.Event()
        self._closed = False
        self.submitted = 0
        self.collected = 0
        self._thread = threading.Thread(target=self._run, name="live-preview", daemon=True)
        self._thread.start()

    # -- reader side -------------------------------------------------------------
    def submit(self, ids: Sequence[str], import_id: str | None) -> bool:
        if self._closed or self._cancel.is_set() or not ids:
            return False
        self.submitted += 1
        try:
            self._queue.put_nowait((self.submitted, tuple(ids), import_id))
        except queue.Full:
            self._done.put(BatchDone(self.submitted, skipped=True))
            return False
        return True

    def completions(self) -> list[BatchDone]:
        out: list[BatchDone] = []
        while True:
            try:
                out.append(self._done.get_nowait())
            except queue.Empty:
                break
        self.collected += len(out)
        return out

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._queue.put(None)

    def cancel(self) -> None:
        """Drop the batches not started yet (the one in progress finishes); also closes the queue."""
        self._cancel.set()
        self.close()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def join(self, timeout: float | None = None) -> bool:
        self._thread.join(timeout)
        return not self._thread.is_alive()

    # -- worker thread -------------------------------------------------------------
    def _run(self) -> None:
        from ..intelligence.conversation_analyzer import extend_keyword_model, stream_keyword_model
        from ..pipeline import PipelineBusy

        keywords = None
        included: set[str] = set()  # conversations the keyword model covers
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    return
                seq, ids, import_id = item
                if self._cancel.is_set():
                    self._done.put(BatchDone(seq, skipped=True))
                    continue
                try:
                    # Built once from everything committed so far (the published baseline, on a first sync the
                    # first batch), then each batch's conversations are added before it is analysed.
                    if keywords is None:
                        keywords = stream_keyword_model(self.db, included=included)
                    else:
                        extend_keyword_model(self.db, keywords, ids, included)
                    run_batch = self._run_batch
                    if run_batch is None:
                        from ..pipeline import run_live_batch as run_batch
                    res = run_batch(self.db, self.settings, list(ids), live_run_id=self.live_run_id,
                                    import_id=import_id, keywords=keywords)
                    self._done.put(BatchDone(seq, tuple(res.get("classified") or ())))
                except PipelineBusy:
                    log.info("live preview batch skipped: another pipeline run holds the guard")
                    self._done.put(BatchDone(seq, error="PipelineBusy"))
                except Exception as e:  # noqa: BLE001 - a preview failure never stops the live sync
                    log.warning("live preview batch failed", extra={"error_type": type(e).__name__})
                    self._done.put(BatchDone(seq, error=type(e).__name__))
        finally:
            self.db.close()  # this thread's connection only
