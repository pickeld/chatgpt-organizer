"""Incremental sync: import new exports dropped in the inbox, verify marked plan items, refresh the pipeline.

Runs from the scheduler (through the job runner), `organizer sync`, or the API. A new export is recognised by
its sha256 (not its name); processed files move to `inbox/processed/`. A file the importer rejects as a bad
export (`ExportError`) moves to `inbox/failed/` so it is not retried every interval; any other failure (the
database busy, a crash) leaves it in the inbox for the next run. Inbox processing holds the import lock, so a
CLI sync or import in another process cannot process the same files at the same time.

Drift (spec P9): every imported snapshot is compared with the snapshot before it (`reconcile.compare_snapshots`),
and the result reports what moved between projects, appeared or went missing.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config import Settings
from ..storage.db import Database, dumps, utcnow
from . import reconcile
from .snapshots import latest_snapshot

log = logging.getLogger(__name__)

Progress = Callable[[float, str], None] | None
SYNC_STATE_ID = "incremental"
EXPORT_SUFFIXES = (".zip", ".json")
MIN_FILE_AGE_SECONDS = 30.0  # a file modified more recently may still be being copied in
DRIFT_LIST_LIMIT = 200  # ids listed per drift category (counts are always exact)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _already_imported(db: Database, sha: str) -> str | None:
    # Importers may store the digest with or without a "sha256:" prefix.
    v = db.scalar("SELECT id FROM imports WHERE status = 'succeeded' AND source_sha256 IN (?, ?) LIMIT 1",
                  (sha, f"sha256:{sha}"))
    return None if v is None else str(v)


def _move(src: Path, dest_dir: Path) -> Path | None:
    """Move `src` into `dest_dir` under a stamped name; None when `src` is already gone."""
    if not src.exists():
        return None
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    dest = dest_dir / f"{stamp}-{src.name}"
    n = 1
    while dest.exists():
        dest = dest_dir / f"{stamp}-{n}-{src.name}"
        n += 1
    try:
        shutil.move(str(src), dest)
    except FileNotFoundError:
        return None
    return dest


def inbox_candidates(inbox: Path, *, min_age: float = MIN_FILE_AGE_SECONDS) -> list[Path]:
    if not inbox.is_dir():
        return []
    now = time.time()
    files = [
        p for p in inbox.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in EXPORT_SUFFIXES
        and now - p.stat().st_mtime >= min_age
    ]
    return sorted(files, key=lambda p: (p.stat().st_mtime, p.name))


def drift_summary(db: Database, old_snapshot_id: str | None, new_snapshot_id: str | None) -> dict[str, Any] | None:
    """`reconcile.compare_snapshots` with id lists capped at DRIFT_LIST_LIMIT; None without two snapshots."""
    if not old_snapshot_id or not new_snapshot_id or old_snapshot_id == new_snapshot_id:
        return None
    try:
        d = reconcile.compare_snapshots(db, old_snapshot_id, new_snapshot_id)
    except Exception as e:  # noqa: BLE001 - drift is informational
        log.warning("drift report failed", extra={"error_type": type(e).__name__})
        return {"error": type(e).__name__}
    lists = ("moved", "new", "missing", "content_changed", "membership_became_known", "membership_became_unknown")
    out = {k: v for k, v in d.items() if k not in lists}
    for k in lists:
        out[k] = d[k][:DRIFT_LIST_LIMIT]
    out["truncated"] = any(len(d[k]) > DRIFT_LIST_LIMIT for k in lists)
    return out


def pending_conversations(db: Database) -> int:
    """Unanalysed conversations, and those left with a live sync preview of a run whose import did not land."""
    from ..classification.results import stale_preview_sql
    from .chatgpt_sync import active_live_run_id

    return int(db.scalar(
        "SELECT COUNT(*) FROM conversations c WHERE c.missing_in_source = 0 "  # noqa: S608
        "AND (c.analyzed_hash IS NULL OR c.analyzed_hash != c.content_hash OR " + stale_preview_sql("c.id") + ")",
        (active_live_run_id(db),)) or 0)


def _within_min_gap(db: Database, settings: Settings, now: float) -> bool:
    """An automatic live attempt this soon after the last one that sent a request is skipped (with catch-up runs
    on, a tick right after a catch-up run must not crawl again). Off with the catch-up kill switch."""
    from ..scheduler import catch_up
    from . import chatgpt_sync

    cfg = settings.organizer.sync
    if not cfg.catch_up_enabled:
        return False
    finished = catch_up.last_sent_finished(chatgpt_sync.load_state(db), catch_up.load_row(db))
    return finished is not None and 0 <= now - finished < cfg.catch_up_min_gap_minutes * 60


def run_sync(db: Database, settings: Settings, *, actor: str = "scheduler", progress: Progress = None,
             min_file_age: float = MIN_FILE_AGE_SECONDS, unattended: bool | None = None,
             live_kwargs: dict[str, Any] | None = None, on_stage: Callable[[str], None] | None = None,
             job_id: str | None = None, job_kind: str | None = None,
             events: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Import new inbox exports, then the read-only live sync when enabled, verify plan items against each new
    snapshot, and run the incremental pipeline once.

    `unattended` (default: `actor == "scheduler"`) makes the live step respect a pause after an auth / access /
    schema failure; an operator's run clears it. An unattended live step is also skipped (`min_gap`) within
    `sync.catch_up_min_gap_minutes` of the last live attempt that sent a request while catch-up runs are on.
    `live_kwargs` go to `chatgpt_sync.run_live_sync` (tests).
    `job_id` / `job_kind` identify the job for the live step's `running` progress (None for the CLI); `on_stage`
    gets the live and pipeline stages, `events` the live step's significant count-only lines (CLI).

    Progress: with live sync enabled the inbox gets 0-15 %, the live step 15-70 % and the pipeline 70-100 %;
    without it the inbox gets 0-40 % and the pipeline the rest."""
    from ..pipeline import run_pipeline
    from ..services import lazy

    live_on = settings.live_sync.enabled
    inbox_hi, live_hi = (0.15, 0.70) if live_on else (0.4, 0.4)
    last = {"f": 0.0}

    def report(f: float, msg: str) -> None:
        if progress is not None:
            last["f"] = max(last["f"], max(0.0, min(1.0, f)))  # monotonic across steps
            progress(last["f"], msg)

    started = utcnow()
    inbox = settings.inbox_dir
    inbox.mkdir(parents=True, exist_ok=True)
    files = inbox_candidates(inbox, min_age=min_file_age)
    imported: list[dict[str, Any]] = []
    duplicates: list[str] = []
    errors: list[dict[str, Any]] = []
    busy: str | None = None
    before = latest_snapshot(db)
    first_snapshot: str | None = None if before is None else str(before["id"])
    prev_snapshot = first_snapshot

    if files:
        importer = lazy("integrations.export_importer")  # Unavailable propagates: nothing can be imported
        try:
            with importer.import_lock(db):
                for i, path in enumerate(files):
                    prev_snapshot = _sync_file(db, importer, path, inbox, actor=actor, prev_snapshot=prev_snapshot,
                                               report=report, lo=inbox_hi * i / len(files),
                                               hi=inbox_hi * (i + 1) / len(files), imported=imported,
                                               duplicates=duplicates, errors=errors)
        except importer.ImportBusy as e:
            busy = str(e)
            log.info("inbox left for the next run: another import is running")

    live: dict[str, Any] | None = None
    if live_on and busy is None:  # the import lock is released here: the live step takes it for its details
        from . import chatgpt_sync

        automatic = actor == "scheduler" if unattended is None else unattended
        wall = (live_kwargs or {}).get("wall") or time.time
        if automatic and _within_min_gap(db, settings, wall()):
            live = {"summary": None, "skipped": "min_gap", "import": None, "verification": None, "landed": False}
        else:
            live = chatgpt_sync.run_live_sync(
                db, settings, actor=actor, unattended=automatic,
                progress=lambda f, m: report(inbox_hi + (live_hi - inbox_hi) * f, m), on_stage=on_stage,
                job_id=job_id, job_kind=job_kind, events=events, **(live_kwargs or {}))
        if live["landed"]:
            prev_snapshot = live["import"]["snapshot_id"]

    pending = pending_conversations(db)
    pipeline: dict[str, Any] | None = None
    if busy is None and (imported or pending or (live and live["landed"])):
        def sub(f: float, m: str) -> None:
            report(live_hi + (1.0 - live_hi) * f, m)

        try:
            pipeline = run_pipeline(db, settings, only_changed=True, progress=sub, actor=actor, on_stage=on_stage)
        except Exception:
            if live and live["landed"]:
                from . import chatgpt_sync

                live["summary"] = chatgpt_sync.mark_pipeline_failed(db, live["summary"], actor=actor)
            raise
    drift = drift_summary(db, first_snapshot, prev_snapshot)
    status = "busy" if busy is not None else "succeeded" if not errors else "partial"
    live_out = None if live is None else (live["summary"] if live["summary"] is not None
                                          else {"skipped": live["skipped"]})
    result = {
        "started_at": started,
        "finished_at": utcnow(),
        "status": status,
        "files_seen": len(files),
        "imported": imported,
        "duplicates": duplicates,
        "errors": errors,
        "pending_before_pipeline": pending,
        "pipeline": pipeline,
        "drift": drift,
        "message": busy,
        "live_sync": live_out,
    }
    if live is not None and live["landed"]:
        result["live_verification"] = live["verification"]
    with db.tx() as c:
        c.execute(
            "INSERT INTO sync_state (id, last_sync_at, cursor, status, details) VALUES (?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET last_sync_at = excluded.last_sync_at, status = excluded.status, "
            "details = excluded.details",
            (SYNC_STATE_ID, result["finished_at"], None, status,
             dumps({k: result[k] for k in ("files_seen", "duplicates", "errors", "pending_before_pipeline", "message")}
                   | {"imported": [x["import_id"] for x in imported],
                      "live_sync": None if live_out is None else {k: live_out.get(k) for k in
                                                                   ("status", "skipped", "import_id", "issue")},
                      "drift": None if drift is None else {k: drift.get(k) for k in
                                                           ("old_snapshot_id", "new_snapshot_id", "counts",
                                                            "missing_reliable", "error")}})),
        )
    db.audit(actor, "sync.run", "sync", SYNC_STATE_ID, {
        "files_seen": len(files), "imported": len(imported), "duplicates": len(duplicates), "errors": len(errors),
        "pipeline": pipeline is not None, "busy": busy is not None,
        "drift": None if drift is None else drift.get("counts"),
        "live_sync": None if live_out is None else live_out.get("status") or live_out.get("skipped"),
    })
    report(1.0, "sync done")
    return result


def _sync_file(db: Database, importer: Any, path: Path, inbox: Path, *, actor: str, prev_snapshot: str | None,
               report: Callable[[float, str], None], lo: float, hi: float, imported: list[dict[str, Any]],
               duplicates: list[str], errors: list[dict[str, Any]]) -> str | None:
    """Import one inbox file (caller holds the import lock). Returns the newest snapshot id afterwards."""
    from ..services import as_dict, lazy

    report(lo, f"checking {path.name}")
    try:
        sha = sha256_file(path)
    except FileNotFoundError:  # taken by someone else meanwhile
        return prev_snapshot
    if (prev := _already_imported(db, sha)) is not None:
        _move(path, inbox / "processed")
        duplicates.append(path.name)
        log.info("inbox file already imported", extra={"import_id": prev})
        return prev_snapshot
    try:
        res = as_dict(importer.import_export(db, path, actor=actor, source_name=path.name,
                                             progress=lambda f, m: report(lo + (hi - lo) * f, m)))
    except importer.ImportBusy:
        raise
    except importer.ExportError as e:  # the file itself is unusable: park it so it is not retried forever
        log.error("inbox import failed", extra={"error_type": type(e).__name__})
        _move(path, inbox / "failed")
        errors.append({"file": path.name, "error": f"{type(e).__name__}: {str(e)[:300]}", "retry": False})
        return prev_snapshot
    except Exception as e:  # noqa: BLE001 - transient (database busy, crash): keep the file for the next run
        log.error("inbox import failed; will retry", extra={"error_type": type(e).__name__})
        errors.append({"file": path.name, "error": f"{type(e).__name__}: {str(e)[:300]}", "retry": True})
        return prev_snapshot
    verification: dict[str, Any] = {}
    snapshot_id = res.get("snapshot_id")
    if snapshot_id:
        try:
            executor = lazy("execution.executor")
            verification = as_dict(executor.verify_against_snapshot(db, snapshot_id))
        except Exception as e:  # noqa: BLE001 - verification problems must not lose the import
            verification = {"error": f"{type(e).__name__}"}
    _move(path, inbox / "processed")
    imported.append({"file": path.name, "import_id": res.get("import_id"), "snapshot_id": snapshot_id,
                     "stats": res.get("stats"), "verification": verification,
                     "drift": drift_summary(db, prev_snapshot, snapshot_id)})
    return snapshot_id or prev_snapshot
