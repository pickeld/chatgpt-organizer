"""Incremental sync: import new exports dropped in the inbox, verify marked plan items, refresh the pipeline.

Runs from the scheduler (through the job runner), `organizer sync`, or the API. A new export is recognised by
its sha256 (not its name); processed files move to `inbox/processed/`, files that fail to import move to
`inbox/failed/` so a broken file is not retried every interval.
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

log = logging.getLogger(__name__)

Progress = Callable[[float, str], None] | None
SYNC_STATE_ID = "incremental"
EXPORT_SUFFIXES = (".zip", ".json")
MIN_FILE_AGE_SECONDS = 30.0  # a file modified more recently may still be being copied in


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


def _move(src: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    dest = dest_dir / f"{stamp}-{src.name}"
    n = 1
    while dest.exists():
        dest = dest_dir / f"{stamp}-{n}-{src.name}"
        n += 1
    shutil.move(str(src), dest)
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


def _drift(db: Database) -> dict[str, Any] | None:
    """Drift info from discovery.reconcile when that module offers it (optional)."""
    try:
        from . import reconcile  # type: ignore[attr-defined]
    except ImportError:
        return None
    for name in ("drift_report", "detect_drift", "drift_summary"):
        fn = getattr(reconcile, name, None)
        if callable(fn):
            try:
                res = fn(db)
                from ..services import as_dict

                return as_dict(res)
            except Exception as e:  # noqa: BLE001 - drift is informational
                log.warning("drift report failed", extra={"error_type": type(e).__name__})
                return {"error": type(e).__name__}
    return None


def pending_conversations(db: Database) -> int:
    return int(db.scalar(
        "SELECT COUNT(*) FROM conversations WHERE missing_in_source = 0 "
        "AND (analyzed_hash IS NULL OR analyzed_hash != content_hash)") or 0)


def run_sync(db: Database, settings: Settings, *, actor: str = "scheduler", progress: Progress = None,
             min_file_age: float = MIN_FILE_AGE_SECONDS) -> dict[str, Any]:
    """Import new inbox exports, verify plan items against each new snapshot, run the incremental pipeline."""
    from ..pipeline import run_pipeline
    from ..services import as_dict, lazy

    def report(f: float, msg: str) -> None:
        if progress is not None:
            progress(max(0.0, min(1.0, f)), msg)

    started = utcnow()
    inbox = settings.inbox_dir
    inbox.mkdir(parents=True, exist_ok=True)
    files = inbox_candidates(inbox, min_age=min_file_age)
    imported: list[dict[str, Any]] = []
    duplicates: list[str] = []
    errors: list[dict[str, str]] = []

    for i, path in enumerate(files):
        base = 0.4 * i / max(1, len(files))
        report(base, f"checking {path.name}")
        sha = sha256_file(path)
        if (prev := _already_imported(db, sha)) is not None:
            _move(path, inbox / "processed")
            duplicates.append(path.name)
            log.info("inbox file already imported", extra={"import_id": prev})
            continue
        importer = lazy("integrations.export_importer")  # Unavailable propagates: nothing can be imported
        try:
            res = as_dict(importer.import_export(db, path, actor=actor, progress=None))
            verification: dict[str, Any] = {}
            if res.get("snapshot_id"):
                try:
                    executor = lazy("execution.executor")
                    verification = as_dict(executor.verify_against_snapshot(db, res["snapshot_id"]))
                except Exception as e:  # noqa: BLE001 - verification problems must not lose the import
                    verification = {"error": f"{type(e).__name__}"}
            _move(path, inbox / "processed")
            imported.append({"file": path.name, "import_id": res.get("import_id"),
                             "snapshot_id": res.get("snapshot_id"), "stats": res.get("stats"),
                             "verification": verification})
        except Exception as e:  # noqa: BLE001 - one bad file must not block the others
            log.error("inbox import failed", extra={"error_type": type(e).__name__})
            _move(path, inbox / "failed")
            errors.append({"file": path.name, "error": f"{type(e).__name__}: {str(e)[:300]}"})

    pending = pending_conversations(db)
    pipeline: dict[str, Any] | None = None
    if imported or pending:
        def sub(f: float, m: str) -> None:
            report(0.4 + 0.6 * f, m)

        pipeline = run_pipeline(db, settings, only_changed=True, progress=sub, actor=actor)
    drift = _drift(db)
    status = "succeeded" if not errors else "partial"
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
    }
    with db.tx() as c:
        c.execute(
            "INSERT INTO sync_state (id, last_sync_at, cursor, status, details) VALUES (?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET last_sync_at = excluded.last_sync_at, status = excluded.status, "
            "details = excluded.details",
            (SYNC_STATE_ID, result["finished_at"], None, status,
             dumps({k: result[k] for k in ("files_seen", "duplicates", "errors", "pending_before_pipeline")}
                   | {"imported": [x["import_id"] for x in imported], "drift": drift})),
        )
    db.audit(actor, "sync.run", "sync", SYNC_STATE_ID, {
        "files_seen": len(files), "imported": len(imported), "duplicates": len(duplicates), "errors": len(errors),
        "pipeline": pipeline is not None,
    })
    report(1.0, "sync done")
    return result
