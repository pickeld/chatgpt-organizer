"""Pipeline orchestration: analyze -> embed -> profile -> name -> overlap -> classify -> (plan).

Each stage calls one contract function from docs/ARCHITECTURE.md. Stage modules are imported lazily so this
module imports before every part exists. Async contract functions are awaited with `asyncio.run` (the
pipeline runs in a job thread, the CLI or an MCP worker thread, never on the API's event loop).

Every pass holds the per-database pipeline guard (`pipeline_guard`): ordinary runs and live sync preview batches
(`run_live_batch`) never overlap, in this process or another. Lock order: a pipeline path never takes the import
lock while holding the guard (a live sync holds the import lock while its preview worker waits for the guard).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from typing import IO, Any

from .config import Settings
from .storage.db import Database

try:
    import fcntl
except ImportError:  # pragma: no cover - not POSIX: the guard is then per process only
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

Progress = Callable[[float, str], None] | None

STAGES: tuple[str, ...] = ("analyze", "embed", "profile", "name", "overlap", "classify", "plan")
DEFAULT_STAGES: tuple[str, ...] = STAGES[:-1]  # "plan" only when requested
# Relative cost of each stage, used to map stage progress onto one overall fraction.
_WEIGHTS = {"analyze": 0.25, "embed": 0.2, "profile": 0.12, "name": 0.05, "overlap": 0.05, "classify": 0.28,
            "plan": 0.05}


class PipelineError(RuntimeError):
    """A stage failed. `stage` names it; `partial` holds the results of the stages that finished."""

    def __init__(self, stage: str, cause: BaseException, partial: dict[str, Any]):
        super().__init__(f"stage {stage} failed: {type(cause).__name__}: {cause}")
        self.stage = stage
        self.partial = partial


class PipelineBusy(RuntimeError):
    """Another pipeline pass for this database holds the guard (this process or another one)."""


@dataclass
class _HeldGuard:
    owner: int
    depth: int
    handle: IO[str] | None = None


_GUARD = threading.Condition()
_GUARDS: dict[str, _HeldGuard] = {}
_GUARD_POLL_SECONDS = 0.05


def _guard_file(db: Database) -> str | None:
    return None if db.path == ":memory:" else f"{db.path}.pipeline-lock"


def _lock_guard_file(path: str | None, deadline: float | None) -> IO[str] | None:
    if path is None or fcntl is None:
        return None
    handle = open(path, "a+", encoding="utf-8")  # noqa: SIM115 - closed on release
    try:
        if deadline is None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            return handle
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return handle
            except OSError:
                if time.monotonic() >= deadline:
                    raise PipelineBusy("another pipeline run (perhaps the CLI or the server) is in progress") from None
                time.sleep(_GUARD_POLL_SECONDS)
    except BaseException:
        handle.close()
        raise


@contextmanager
def pipeline_guard(db: Database, *, timeout: float | None = None) -> Iterator[None]:
    """Hold the pipeline guard of `db`: one pipeline pass at a time, across threads (a condition) and processes
    (`flock` on a file next to the database). Re-entrant within one thread.

    `timeout=None` waits as long as it takes; otherwise `PipelineBusy` once `timeout` seconds have passed.
    """
    path = _guard_file(db)
    key = path or f"memory:{id(db)}"
    me = threading.get_ident()
    deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
    with _GUARD:
        while True:
            held = _GUARDS.get(key)
            if held is None:
                held = _GUARDS[key] = _HeldGuard(me, 1)
                fresh = True
                break
            if held.owner == me:
                held.depth += 1
                fresh = False
                break
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                raise PipelineBusy("another pipeline run is in progress")
            _GUARD.wait(left)
    try:
        if fresh:
            held.handle = _lock_guard_file(path, deadline)
        yield
    finally:
        with _GUARD:
            held.depth -= 1
            if held.depth == 0:
                _GUARDS.pop(key, None)
                if held.handle is not None:
                    try:
                        if fcntl is not None:
                            fcntl.flock(held.handle.fileno(), fcntl.LOCK_UN)
                    finally:
                        held.handle.close()
                _GUARD.notify_all()


def _run_coro(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # Called from inside an event loop: run the coroutine on its own loop in a helper thread.
    with ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(asyncio.run, coro).result()


def call_maybe_async(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call a contract function that may be sync or async and return its result."""
    res = fn(*args, **kwargs)
    if inspect.isawaitable(res):
        return _run_coro(res)
    return res


def normalise_stages(stages: Iterable[str] | None) -> list[str]:
    """Validate and order requested stages. Raises ValueError for unknown names."""
    if stages is None:
        return list(DEFAULT_STAGES)
    wanted = [s.strip().lower() for s in stages if s and s.strip()]
    unknown = sorted(set(wanted) - set(STAGES))
    if unknown:
        raise ValueError(f"unknown pipeline stage(s): {', '.join(unknown)}; valid: {', '.join(STAGES)}")
    if not wanted:
        raise ValueError("no pipeline stages requested")
    return [s for s in STAGES if s in wanted]


def _count(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, list | tuple | dict):
        return len(v)
    return None


def run_pipeline(
    db: Database,
    settings: Settings,
    *,
    stages: Iterable[str] | None = None,
    only_changed: bool = True,
    progress: Progress = None,
    actor: str = "system",
    on_stage: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run the requested stages in order and return per-stage timings and counts.

    `only_changed` limits analyze/embed/classify to new or changed conversations (incremental sync).
    Profiles, names and overlaps are always rebuilt over the whole (frozen) snapshot. Waits for the pipeline
    guard first (a preview batch or another pass may hold it).
    """
    selected = normalise_stages(stages)
    with pipeline_guard(db):
        return _run_pipeline(db, settings, selected, only_changed=only_changed, progress=progress, actor=actor,
                             on_stage=on_stage)


def _run_pipeline(db: Database, settings: Settings, selected: list[str], *, only_changed: bool, progress: Progress,
                  actor: str, on_stage: Callable[[str], None] | None) -> dict[str, Any]:
    from .llm.factory import make_embedder, make_llm

    needs_embedder = any(s in selected for s in ("embed", "profile", "overlap", "classify"))
    embedder = make_embedder(settings) if needs_embedder else None
    llm_mode = "llm" if make_llm(settings) is not None else "heuristic"
    total_w = sum(_WEIGHTS[s] for s in selected) or 1.0
    done_w = 0.0
    results: dict[str, dict[str, Any]] = {}
    t_start = time.perf_counter()

    def report(f: float, msg: str) -> None:
        if progress is not None:
            try:
                progress(max(0.0, min(1.0, f)), msg)
            except Exception:  # noqa: BLE001 - a progress sink must never break the pipeline
                log.debug("progress callback failed", exc_info=True)

    for stage in selected:
        w = _WEIGHTS[stage]
        base = done_w

        def stage_progress(f: float, msg: str = "", _stage: str = stage, _base: float = base,
                           _w: float = w) -> None:
            report((_base + _w * max(0.0, min(1.0, float(f)))) / total_w, f"{_stage}: {msg}" if msg else _stage)

        if on_stage is not None:
            on_stage(stage)
        report(base / total_w, f"{stage}: starting")
        t0 = time.perf_counter()
        try:
            summary = _run_stage(stage, db, settings, embedder, only_changed=only_changed,
                                 progress=stage_progress, actor=actor)
        except Exception as e:
            log.error("pipeline stage failed", extra={"stage": stage, "error_type": type(e).__name__})
            raise PipelineError(stage, e, results) from e
        summary["seconds"] = round(time.perf_counter() - t0, 3)
        results[stage] = summary
        done_w += w
        report(done_w / total_w, f"{stage}: done")

    out = {
        "stages": results,
        "order": selected,
        "only_changed": only_changed,
        "llm_mode": llm_mode,
        "embedder": getattr(embedder, "model_id", None),
        "seconds": round(time.perf_counter() - t_start, 3),
    }
    db.audit(actor, "pipeline.run", "pipeline", None, {
        "stages": selected, "only_changed": only_changed, "llm_mode": llm_mode,
        "counts": {k: v.get("count") for k, v in results.items()},
    })
    return out


LIVE_BATCH_GUARD_TIMEOUT = 60.0  # a preview batch waits this long for the guard, then reports a preview failure
# A preview's heuristic analysis is stored (and reused by the final pass) only once the run's keyword model covers
# this many conversations; before that (a first sync's first batches) the final pass analyses them again.
LIVE_KEYWORD_MIN_DOCS = 50


def run_live_batch(db: Database, settings: Settings, conversation_ids: Sequence[str], *, live_run_id: str,
                   import_id: str | None, keywords: Any = None,
                   guard_timeout: float | None = None) -> dict[str, Any]:
    """Live sync preview of one committed batch: analyze -> embed -> classify on `conversation_ids` only.

    Never profiles, names or overlaps; current analyses and document vectors are reused by hash. Analysis uses the
    configured analyzer (the final pass reuses what it stores; a heuristic analysis is stored only once `keywords`,
    the run's keyword model, covers LIVE_KEYWORD_MIN_DOCS conversations); classification is a provisional run
    (heuristic, uncalibrated, see `classification.pipeline.classify_conversations`).
    Returns `{"run_id", "classified": [ids with a new preview result], "analyzed", "embedded", "seconds"}`.
    Raises `PipelineBusy` when the guard is not free within `guard_timeout` seconds (LIVE_BATCH_GUARD_TIMEOUT).
    """
    from .classification.pipeline import classify_conversations
    from .classification.results import is_error_result, result_from_row
    from .indexing.vector_store import embed_conversations
    from .intelligence.conversation_analyzer import analyze_all
    from .llm.factory import make_embedder, make_llm

    ids = list(dict.fromkeys(conversation_ids))
    t0 = time.perf_counter()
    with pipeline_guard(db, timeout=LIVE_BATCH_GUARD_TIMEOUT if guard_timeout is None else guard_timeout):
        embedder = make_embedder(settings)
        store = keywords is None or getattr(keywords, "n_docs", 0) >= LIVE_KEYWORD_MIN_DOCS
        analyzed = call_maybe_async(analyze_all, db, make_llm(settings), only_changed=True, conversation_ids=ids,
                                    keywords=keywords, store_heuristic=store)
        embedded = call_maybe_async(embed_conversations, db, embedder, only_changed=True, conversation_ids=ids)
        run_id = call_maybe_async(classify_conversations, db, settings, None, embedder, conversation_ids=ids,
                                  only_changed=True, provisional={"live_run_id": live_run_id, "import_id": import_id})
    classified = [r["conversation_id"] for r in db.query(
        "SELECT * FROM classification_results WHERE run_id = ? ORDER BY rowid", (run_id,))
        if not is_error_result(result_from_row(r))]
    return {"run_id": run_id, "classified": classified, "analyzed": _count(analyzed), "embedded": _count(embedded),
            "seconds": round(time.perf_counter() - t0, 3)}


def _latest_snapshot_id(db: Database) -> str | None:
    try:
        from .discovery import snapshots
    except ImportError:
        return None
    row = snapshots.latest_snapshot(db)
    if row is None:
        return None
    try:
        return str(row["id"])
    except (KeyError, IndexError, TypeError):
        return getattr(row, "id", None)


def _run_stage(stage: str, db: Database, settings: Settings, embedder: Any, *, only_changed: bool,
               progress: Callable[[float, str], None], actor: str) -> dict[str, Any]:
    from .llm.factory import make_llm

    # A fresh client per stage: each async stage runs on its own event loop (asyncio.run).
    llm = make_llm(settings)
    if stage == "analyze":
        from .intelligence.conversation_analyzer import analyze_all

        n = call_maybe_async(analyze_all, db, llm, only_changed=only_changed, progress=progress)
        return {"count": _count(n)}
    if stage == "embed":
        from .indexing.vector_store import embed_conversations

        n = call_maybe_async(embed_conversations, db, embedder, only_changed=only_changed, progress=progress)
        return {"count": _count(n)}
    if stage == "profile":
        from .intelligence.project_profiler import build_profiles

        profiles = call_maybe_async(build_profiles, db, llm, embedder, snapshot_id=_latest_snapshot_id(db),
                                    progress=progress)
        return {"count": _count(profiles)}
    if stage == "name":
        from .intelligence.project_namer import propose_names

        proposals = call_maybe_async(propose_names, db, llm, settings) or []
        changed = sum(1 for p in proposals if getattr(p, "proposed_name", None))
        return {"count": _count(proposals), "proposals": changed}
    if stage == "overlap":
        from .intelligence.overlap_detector import detect_overlaps

        reports = call_maybe_async(detect_overlaps, db, llm, embedder) or []
        return {"count": _count(reports)}
    if stage == "classify":
        from .classification.pipeline import classify_conversations

        run_id = call_maybe_async(classify_conversations, db, settings, llm, embedder, only_changed=only_changed,
                                  progress=progress)
        decisions = {r["decision"]: r["n"] for r in db.query(
            "SELECT decision, COUNT(*) AS n FROM classification_results WHERE run_id = ? GROUP BY decision",
            (run_id,))}
        return {"run_id": run_id, "count": sum(decisions.values()), "decisions": decisions}
    if stage == "plan":
        from .execution.planner import generate_plan

        plan_id = call_maybe_async(generate_plan, db, settings, actor=actor)
        n = db.scalar("SELECT COUNT(*) FROM plan_items WHERE plan_id = ?", (plan_id,))
        return {"plan_id": plan_id, "count": n}
    raise ValueError(f"unknown stage {stage}")  # pragma: no cover - normalise_stages guards this
