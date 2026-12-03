"""Read-only ChatGPT live sync: fetch with `integrations.chatgpt_reader`, import with the shared importer.

One run (`run_live_sync`):

1. Gates: an unattended run (the scheduler) is skipped while a cooldown is active or after an auth / access /
   schema failure paused it; an explicit run (`Sync now`, `organizer sync`) clears the pause. Credentials are read
   now, never cached across runs. The cooldown is checked again once the outbound lock is held.
2. Listings **outside** the import lock, one request at a time, under the listing share of the request budget:
   main list, archived list (if enabled), project sidebar, each project's conversation list.
3. Details, write batches and the final import **under one** import lock acquisition
   (`export_importer.ProviderWriter`). A snapshot published by another import during the listings rejects the run
   (stale baseline) before any detail request. Details are fetched newest first (unversioned rows oldest-checked
   first, earlier failures last); every `batch_size` validated details (or earlier, before the staged bytes would
   overflow) are committed in their own transaction, so inventory appears while the run continues; the first
   usable detail is committed on its own at once. Each committed batch's accepted ids go to a run-scoped preview
   worker (`live_classify`) that classifies them while fetching continues (provisional results). After the last
   fetch the reader is closed and one final transaction carries unobserved rows forward and publishes the run's
   one snapshot. A controlled stop (budget, or a hard upstream failure after validated details) flushes the staged
   tail and finalizes a partial snapshot; a hard failure before any validated detail publishes nothing.
4. Verify plan items with fresh evidence only (memberships observed without conflict, observed provider names,
   nothing marked after the run started), after the import lock is released, and store the run's summary.
5. Drain the preview worker (bounded; marker and heartbeat kept, stage `verify`), still under the outbound lock.
   A kill here loses previews only: the snapshot, summary, cooldown and pause are already stored.

`sync_state` row `chatgpt_live` keeps `last_run` (a `RunSummary`), the last successful run and its checkpoint,
the cooldown (`retry_at`), the pause, `deferred` (ids of conversations / project listings that failed, retried
last) and `current_run` (count-only progress of the active run, exposed as `running` while its heartbeat is fresh).
Every change is one read-modify-write transaction. Rows `chatgpt_probe:<mode>` keep the latest sanitized probe
receipt per auth mode. Nothing here stores a credential, an email, a title, instructions, a body or a cursor.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

import httpx

from ..config import Settings
from ..integrations.chatgpt_auth import AUTH_MODES, AuthMode, credential_problem, load_credentials
from ..integrations.chatgpt_reader import (
    DEFAULT_COOLDOWN_SECONDS,
    OBJECT_FAILURE_CODES,
    OPERATIONS,
    PAUSE_CODES,
    STOP_CODES,
    BudgetExhausted,
    ChatGPTReader,
    Listed,
    LiveSyncError,
    NotFoundError,
    ResponseTooLarge,
    ScanResult,
    SchemaError,
    SidebarProject,
    precise_epoch,
)
from ..integrations.export_importer import (
    OBJECT_WRITE_ERRORS,
    REMOTE_MEMBERSHIP_SOURCES,
    ImportBusy,
    ImportResult,
    ProviderEvidence,
    ProviderProject,
    ProviderWriter,
    _clean_project_name,
    _epoch,
    import_lock,
    project_membership,
)
from ..storage.db import Database, dumps, loads, new_id, utcnow
from .live_classify import PreviewWorker

try:
    import fcntl
except ImportError:  # pragma: no cover - not POSIX: the outbound lock is then per process only
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

STATE_ID = "chatgpt_live"
PROBE_STATE_PREFIX = "chatgpt_probe:"
DETAIL_RESERVE_SHARE = 3  # a third of the request cap is kept for details so a first import makes progress
PROBE_MAX_REQUESTS = 6
MAX_DEFERRED = 5000  # remembered failed ids per kind (the oldest failures are forgotten first)
# Consecutive per-object failures on conversations not already deferred that stop the run anyway: a systematic
# failure (every detail 403s) must not burn the request budget every hour without pausing.
OBJECT_FAILURE_LIMIT = 5
# No live coverage is verified yet (spec §11): absence never marks a conversation missing and never proves
# "in no project". Flip only after the owner verified the endpoints cover every chat and project scope.
VERIFIED_INVENTORY_COVERAGE = False
VERIFIED_PROJECT_COVERAGE = False
HEARTBEAT_TTL_SECONDS = 120.0  # `running` is shown only while its heartbeat is this fresh (display, never a lock)
# A run whose requests may take longer stores a longer TTL in its marker: one request (and a lazy session exchange
# before it) can take up to twice the request timeout without a heartbeat.
HEARTBEAT_MARGIN_SECONDS = 30.0
MAX_HEARTBEAT_TTL_SECONDS = 2 * 300.0 + HEARTBEAT_MARGIN_SECONDS  # request_timeout_seconds is at most 300
PROGRESS_INTERVAL_SECONDS = 1.0  # routine progress writes at most this often (stage changes and commits at once)
PROGRESS_FIELDS = ("run_id", "job_id", "job_kind", "started_at", "updated_at", "stage", "conversations_seen",
                   "details_total", "details_fetched", "conversations_imported", "batches_committed", "requests",
                   "import_id", "conversations_classified")
# Draining the preview worker after the last fetch: heartbeat cadence, poll interval, and how long the import waits
# for remaining preview batches before dropping the ones not started (then a short grace for the one running).
DRAIN_HEARTBEAT_SECONDS = 10.0
DRAIN_POLL_SECONDS = 0.1
DRAIN_LIMIT_SECONDS = 1800.0
DRAIN_GRACE_SECONDS = 30.0
# Share of the live step's job progress per stage (the caller scales the live step into its own bar).
STAGE_SPANS = {"list": (0.0, 0.15), "fetch": (0.15, 0.9), "import": (0.9, 0.95), "verify": (0.95, 1.0)}

Progress = Callable[[float, str], None] | None
OnStage = Callable[[str], None] | None
Events = Callable[[str], None] | None


class LiveSyncBusy(RuntimeError):
    """Another live sync or probe for this data directory is running (server job or CLI)."""


# --------------------------------------------------------------------------- outbound lock

_OUT_GUARD = threading.Lock()
_OUT_HELD: set[str] = set()


@contextmanager
def outbound_lock(settings: Settings) -> Iterator[None]:
    """At most one outbound ChatGPT run (sync or probe) per data directory, across threads and processes.

    Separate from the import lock: listings and probes never block an export upload (details do, see above).
    """
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    path = settings.data_dir / ".chatgpt-outbound.lock"
    key = str(path.resolve())
    with _OUT_GUARD:
        if key in _OUT_HELD:
            raise LiveSyncBusy("another live sync or connection check is running")
        _OUT_HELD.add(key)
    handle = None
    try:
        if fcntl is not None:
            handle = open(path, "a+", encoding="utf-8")  # noqa: SIM115 - closed below
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise LiveSyncBusy("another live sync or connection check is running") from None
        yield
    finally:
        if handle is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()
        with _OUT_GUARD:
            _OUT_HELD.discard(key)


# --------------------------------------------------------------------------- persisted state


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _now() -> float:
    return datetime.now(UTC).timestamp()


def load_state(db: Database) -> dict[str, Any]:
    row = db.one("SELECT details FROM sync_state WHERE id = ?", (STATE_ID,))
    state = loads(row["details"], {}) if row is not None else {}
    return state if isinstance(state, dict) else {}


def _update_state(db: Database, change: Callable[[dict[str, Any]], str | None]) -> dict[str, Any]:
    """Read-modify-write of the live sync state in one write transaction, so concurrent writers never lose an update.

    `change` edits the state in place and returns the row status (None: the last run's status).
    """
    with db.tx() as c:
        row = c.execute("SELECT details FROM sync_state WHERE id = ?", (STATE_ID,)).fetchone()
        state = loads(row["details"], {}) if row is not None else {}
        if not isinstance(state, dict):
            state = {}
        status = change(state) or (state.get("last_run") or {}).get("status")
        c.execute(
            "INSERT INTO sync_state (id, last_sync_at, cursor, status, details) VALUES (?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET last_sync_at = excluded.last_sync_at, cursor = excluded.cursor, "
            "status = excluded.status, details = excluded.details",
            (STATE_ID, utcnow(), None, status, dumps(state)),
        )
    return state


def cooldown(db: Database, *, now: float) -> tuple[str | None, int]:
    """(retry_at ISO, seconds left) while a rate-limit cooldown is active, else (None, 0)."""
    retry_at = load_state(db).get("retry_at")
    ts = _parse_iso(retry_at)
    if ts is None or ts <= now:
        return None, 0
    return retry_at, max(1, int(ts - now + 0.999))


def last_probe(db: Database, mode: AuthMode) -> dict[str, Any] | None:
    row = db.one("SELECT details FROM sync_state WHERE id = ?", (PROBE_STATE_PREFIX + mode,))
    report = loads(row["details"], None) if row is not None else None
    return report if isinstance(report, dict) else None


def heartbeat_ttl(request_timeout_seconds: float) -> float:
    return min(MAX_HEARTBEAT_TTL_SECONDS,
               max(HEARTBEAT_TTL_SECONDS, 2 * request_timeout_seconds + HEARTBEAT_MARGIN_SECONDS))


def _fresh_marker(marker: Any, now: float) -> bool:
    """A `current_run` marker whose heartbeat is valid and at most its TTL old (or ahead).

    The TTL is the marker's own `heartbeat_ttl` (bounded), else HEARTBEAT_TTL_SECONDS.
    """
    if not isinstance(marker, dict) or not isinstance(marker.get("run_id"), str):
        return False
    ts = _parse_iso(marker.get("updated_at"))
    ttl = marker.get("heartbeat_ttl")
    if not isinstance(ttl, int | float) or isinstance(ttl, bool) or not (
            HEARTBEAT_TTL_SECONDS <= ttl <= MAX_HEARTBEAT_TTL_SECONDS):
        ttl = HEARTBEAT_TTL_SECONDS
    return ts is not None and abs(now - ts) <= ttl


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def running_progress(db: Database, state: dict[str, Any], *, now: float) -> dict[str, Any] | None:
    """`LiveSyncProgress` of the active run, or None (no marker, stale heartbeat, or its job is no longer running).

    A local read: it never recovers imports or changes the state.
    """
    marker = state.get("current_run")
    if not _fresh_marker(marker, now):
        return None
    job_id = marker.get("job_id")
    if job_id is not None:
        if not isinstance(job_id, str) or db.scalar("SELECT status FROM jobs WHERE id = ?", (job_id,)) != "running":
            return None
    total = marker.get("details_total")
    import_id = marker.get("import_id")
    return {
        "run_id": marker["run_id"], "job_id": job_id,
        "job_kind": marker.get("job_kind") if marker.get("job_kind") in ("chatgpt_sync", "sync") else None,
        "started_at": str(marker.get("started_at") or marker["updated_at"]), "updated_at": marker["updated_at"],
        "stage": marker.get("stage") if marker.get("stage") in STAGE_SPANS else "list",
        "conversations_seen": _count(marker.get("conversations_seen")),
        "details_total": None if total is None else _count(total),
        "details_fetched": _count(marker.get("details_fetched")),
        "conversations_imported": _count(marker.get("conversations_imported")),
        "batches_committed": _count(marker.get("batches_committed")),
        "requests": _count(marker.get("requests")),
        "import_id": import_id if isinstance(import_id, str) else None,
        "conversations_classified": _count(marker.get("conversations_classified")),
    }


def active_live_run_id(db: Database, *, now: float | None = None) -> str | None:
    """The run id of the live sync in progress (a fresh `current_run` marker), else None."""
    running = running_progress(db, load_state(db), now=_now() if now is None else now)
    return None if running is None else running["run_id"]


def classification_revision(db: Database) -> str | None:
    """Opaque token that changes whenever classification publishes results (previews or a full pass, also from
    the CLI). None before the first result."""
    row = db.one("SELECT COUNT(*) AS n, MAX(rowid) AS m FROM classification_results")
    return None if row is None or not row["n"] else f"r{row['m']}.{row['n']}"


def live_sync_status(db: Database, settings: Settings, *, env: Any = None, now: float | None = None) -> dict[str, Any]:
    """`LiveSyncStatus` (docs/API.md). Local state only: never contacts ChatGPT, never shows a credential.

    `next_run` and `backlog` are null here; the status routes fill them from the schedule projection.
    """
    cfg = settings.live_sync
    creds = load_credentials(env)
    state = load_state(db)
    now = now if now is not None else _now()
    retry_at, _ = cooldown(db, now=now)
    return {
        "enabled": cfg.enabled,
        "configured": creds.configured(cfg.auth_mode),
        "auth_mode": cfg.auth_mode,
        "probe_modes": creds.modes(),
        "last_run": state.get("last_run"),
        "retry_at": retry_at,
        "last_probe": {m: last_probe(db, m) for m in AUTH_MODES},
        "paused": bool(state.get("paused")),
        "running": running_progress(db, state, now=now),
        "classification_revision": classification_revision(db),
        "next_run": None,
        "backlog": None,
    }


def summary(started_at: str, status: str, *, requests: int = 0, inventory_complete: bool = False,
            conversations_seen: int = 0, details_fetched: int = 0, conversations_imported: int = 0,
            projects_seen: int = 0, import_id: str | None = None, snapshot_id: str | None = None,
            issue: dict[str, Any] | None = None) -> dict[str, Any]:
    """A `RunSummary` (docs/API.md): counts, ids and an allowlisted issue. No upstream text."""
    return {"started_at": started_at, "finished_at": utcnow(), "status": status,
            "inventory_complete": inventory_complete, "requests": requests,
            "conversations_seen": conversations_seen, "details_fetched": details_fetched,
            "conversations_imported": conversations_imported, "projects_seen": projects_seen,
            "import_id": import_id, "snapshot_id": snapshot_id, "issue": issue}


def _issue(code: str, operation: str | None = None, http_status: int | None = None) -> dict[str, Any]:
    return {"code": code, "operation": operation, "http_status": http_status}


@dataclass(frozen=True)
class Deferral:
    """Objects that failed this run (retried last, oldest failure first) and objects read fine (no longer deferred).

    Kept in the state as `deferred: {conversations: {id: failed_at}, projects: {id: failed_at}}`: ids only.
    """

    at: str
    conversations_ok: frozenset[str] = frozenset()
    conversations_failed: frozenset[str] = frozenset()
    projects_ok: frozenset[str] = frozenset()
    projects_failed: frozenset[str] = frozenset()

    def apply(self, state: dict[str, Any]) -> None:
        deferred = state.get("deferred") if isinstance(state.get("deferred"), dict) else {}
        for kind, ok, failed in (("conversations", self.conversations_ok, self.conversations_failed),
                                 ("projects", self.projects_ok, self.projects_failed)):
            known = deferred.get(kind) if isinstance(deferred.get(kind), dict) else {}
            entries = {k: v for k, v in known.items() if k not in ok and isinstance(v, str)}
            entries.update(dict.fromkeys(failed, self.at))
            if len(entries) > MAX_DEFERRED:
                entries = dict(sorted(entries.items(), key=lambda kv: kv[1])[-MAX_DEFERRED:])
            deferred[kind] = entries
        state["deferred"] = deferred


def record_run(db: Database, run: dict[str, Any], *, actor: str, checkpoint: dict[str, Any] | None = None,
               retry_at: float | None = None, pause_code: str | None = None,
               deferral: Deferral | None = None, run_id: str | None = None,
               if_import_id: str | None = None) -> None:
    """Store a run's terminal summary, cooldown, pause and deferral in one read-modify-write.

    `run_id` clears that run's `current_run` marker (never another run's). `if_import_id` replaces the summary
    only while it still describes that import (a late pipeline failure of an older run). A cooldown never shortens
    one already stored. A busy contender never calls this (see `run_live_sync`).
    """
    def change(state: dict[str, Any]) -> str:
        current = state.get("current_run")
        keep = if_import_id is not None and (state.get("last_run") or {}).get("import_id") != if_import_id
        if not keep:
            state["last_run"] = run
            if run["status"] in ("succeeded", "partial") and run["import_id"]:
                state["last_success"] = run
                if checkpoint is not None:
                    state["checkpoint"] = checkpoint  # a later failed attempt keeps this one
        if retry_at is not None:
            stored = _parse_iso(state.get("retry_at"))
            state["retry_at"] = _iso(max(retry_at, stored or 0.0))
        if pause_code is not None:
            state["paused"], state["pause_code"] = True, pause_code
        if deferral is not None:
            deferral.apply(state)
        if run_id is not None and isinstance(current, dict) and current.get("run_id") == run_id:
            state.pop("current_run", None)
        return str((state.get("last_run") or run)["status"])

    _update_state(db, change)
    db.audit(actor, "live_sync.run", "sync", STATE_ID, {k: v for k, v in run.items()})


def _clear_marker(db: Database, run_id: str) -> None:
    def change(state: dict[str, Any]) -> None:
        current = state.get("current_run")
        if isinstance(current, dict) and current.get("run_id") == run_id:
            state.pop("current_run", None)

    _update_state(db, change)


def _resume(db: Database, actor: str) -> None:
    if not load_state(db).get("paused"):
        return
    previous: dict[str, Any] = {}

    def change(state: dict[str, Any]) -> None:
        if state.get("paused"):
            previous["code"] = state.pop("pause_code", None)
            state["paused"] = False

    _update_state(db, change)
    if previous:
        db.audit(actor, "live_sync.resumed", "sync", STATE_ID, {"previous_pause": previous["code"]})


# --------------------------------------------------------------------------- progress


class _Progress:
    """Count-only progress of one run: the `current_run` marker, the job's stage / progress / message, CLI events.

    Never a title, id from ChatGPT, credential or upstream text. Routine updates are written at most once per
    PROGRESS_INTERVAL_SECONDS; stage changes and committed batches at once (a commit inside its batch transaction).
    """

    def __init__(self, db: Database, *, run_id: str, job_id: str | None, job_kind: str | None, started_at: str,
                 wall: Callable[[], float], clock: Callable[[], float], progress: Progress, on_stage: OnStage,
                 events: Events, ttl: float = HEARTBEAT_TTL_SECONDS):
        self.db, self.wall, self.clock = db, wall, clock
        self._progress, self._on_stage, self._events = progress, on_stage, events
        self.marker: dict[str, Any] = {
            "run_id": run_id, "job_id": job_id, "job_kind": job_kind, "started_at": started_at,
            "updated_at": _iso(wall()), "stage": "list", "conversations_seen": 0, "details_total": None,
            "details_fetched": 0, "conversations_imported": 0, "batches_committed": 0, "requests": 0,
            "import_id": None, "conversations_classified": 0, "heartbeat_ttl": ttl}
        self.worker: PreviewWorker | None = None  # the run's preview worker (completions are read on this thread)
        self.classified: set[str] = set()
        self.preview_failures: Counter[str] = Counter()
        self.preview_dropped = 0
        self.draining = False  # the summary is stored; only the remaining preview batches are left
        self.seen: set[str] = set()
        self.attempts = 0  # logical finished detail attempts (read, 404 or skipped object; a 429 retry is not one)
        self.reader: ChatGPTReader | None = None
        self.listing_cap = 1
        self._written: float | None = None
        self._fraction = 0.0
        self._retry_seen = 0

    # -- outputs ---------------------------------------------------------------
    def _write(self, marker: dict[str, Any]) -> None:
        def change(state: dict[str, Any]) -> None:
            state["current_run"] = dict(marker)  # we hold the outbound lock: any other marker is a dead run's

        try:
            _update_state(self.db, change)
        except Exception:  # noqa: BLE001 - progress is best effort outside a batch transaction
            log.debug("live sync progress write failed", exc_info=True)

    def _message(self, marker: dict[str, Any] | None = None) -> str:
        m = marker or self.marker
        if self.draining:
            return (f"Finishing live classification: {m['conversations_classified']} of "
                    f"{m['conversations_imported']} imported classified")
        if m["stage"] == "list":
            return f"Listing ChatGPT conversations: {m['conversations_seen']} seen"
        if m["stage"] == "fetch":
            classified = f"; {m['conversations_classified']} classified" if m["conversations_classified"] else ""
            return (f"{m['details_fetched']} of {m['details_total']} details fetched; "
                    f"{m['conversations_imported']} imported{classified}")
        if m["stage"] == "import":
            return f"Finishing the import: {m['conversations_imported']} imported"
        return "Verifying plan items"

    def _job(self, message: str | None = None) -> None:
        if self._progress is None:
            return
        lo, hi = STAGE_SPANS[self.marker["stage"]]
        if self.marker["stage"] == "list":
            done = min(1.0, self.marker["requests"] / max(1, self.listing_cap))
        elif self.marker["stage"] == "fetch":
            total = self.marker["details_total"] or 0
            done = min(1.0, self.attempts / total) if total else 1.0
        else:
            done = 0.0
        self._fraction = max(self._fraction, lo + (hi - lo) * done)
        try:
            self._progress(self._fraction, message or self._message())
        except Exception:  # noqa: BLE001 - a progress sink must never break the run
            log.debug("live sync progress callback failed", exc_info=True)

    def event(self, message: str) -> None:
        if self._events is not None:
            try:
                self._events(message)
            except Exception:  # noqa: BLE001
                log.debug("live sync event callback failed", exc_info=True)

    def absorb(self) -> bool:
        """Read finished preview batches (their results are committed) into the marker. True when it changed."""
        if self.worker is None:
            return False
        changed = False
        for done in self.worker.completions():
            if done.error is not None:
                self.preview_failures[done.error] += 1
            elif done.skipped:
                self.preview_dropped += 1
            new = set(done.classified) - self.classified
            if new:
                self.classified |= new
                changed = True
        if changed:
            self.marker["conversations_classified"] = len(self.classified)
        return changed

    def preview_warnings(self) -> list[str]:
        out: list[str] = []
        failed = sum(self.preview_failures.values())
        if failed:
            out.append(f"live classification preview failed for {failed} batch(es) "
                       f"({', '.join(sorted(self.preview_failures))}); the full pass after the import classifies them")
        if self.preview_dropped:
            out.append(f"{self.preview_dropped} live classification preview batch(es) were not run or not waited "
                       "for (the live sync stopped waiting); the full pass after the import classifies them")
        return out

    def tick(self, *, force: bool = False, message: str | None = None) -> None:
        if self.absorb():
            force = True  # a preview batch published results: show its count now
        if self.reader is not None:
            self.marker["requests"] = self.reader.requests
        now = self.clock()
        if not force and self._written is not None and now - self._written < PROGRESS_INTERVAL_SECONDS:
            return
        self._written = now
        self.marker["updated_at"] = _iso(self.wall())
        self._write(self.marker)
        self._job(message)

    # -- inputs ----------------------------------------------------------------
    def start(self) -> None:
        self.stage("list")

    def attach(self, reader: ChatGPTReader) -> None:
        self.reader = reader
        cap = reader.cfg.max_requests_per_run
        self.listing_cap = max(1, cap - max(1, cap // DETAIL_RESERVE_SHARE))  # the listing share (see `crawl`)
        reader.on_wait = self.waiting

    def stage(self, name: str, *, details_total: int | None = None) -> None:
        self.marker["stage"] = name
        if name == "fetch":
            self.marker["details_total"] = details_total
        if self._on_stage is not None:
            try:
                self._on_stage(name)
            except Exception:  # noqa: BLE001
                log.debug("live sync stage callback failed", exc_info=True)
        self.tick(force=True)
        self.event({"list": "live sync: listing ChatGPT conversations",
                    "fetch": f"live sync: fetching {details_total} conversation detail(s)",
                    "import": "live sync: finishing the import",
                    "verify": "live sync: verifying plan items"}[name])

    def page(self, items: list[Listed]) -> None:
        self.seen.update(i.id for i in items if not i.echo)
        self.marker["conversations_seen"] = len(self.seen)
        self.tick()

    def listed(self, count: int) -> None:
        self.marker["conversations_seen"] = count
        self.seen.clear()

    def attempt(self, *, fetched: bool = False) -> None:
        self.attempts += 1
        if fetched:
            self.marker["details_fetched"] += 1
        self.tick()

    def waiting(self, kind: str, left: float) -> None:
        if kind == "retry":
            retries = self.reader.retries if self.reader is not None else 0
            if retries != self._retry_seen:
                self._retry_seen = retries
                self.event(f"live sync: ChatGPT rate-limited the run; waiting {int(left + 0.999)} s to retry")
                self.tick(force=True, message="Waiting to retry ChatGPT")
                return
            self.tick(message="Waiting to retry ChatGPT")
        else:
            self.tick()

    def publish_commit(self, import_id: str, imported: int, batches: int) -> None:
        """Inside the batch transaction: the committed counters, import id and job message commit with the data.

        The job message is written here, not through `progress`, whose throttle would drop it.
        """
        if self.reader is not None:
            self.marker["requests"] = self.reader.requests
        marker = {**self.marker, "import_id": import_id, "conversations_imported": imported,
                  "batches_committed": batches, "updated_at": _iso(self.wall())}

        def change(state: dict[str, Any]) -> None:
            state["current_run"] = marker

        _update_state(self.db, change)
        if self._progress is not None and marker["job_id"] is not None:
            with self.db.tx() as c:
                c.execute("UPDATE jobs SET message = ? WHERE id = ? AND status = 'running'",
                          (self._message(marker), marker["job_id"]))

    def committed(self, import_id: str, imported: int, batches: int) -> None:
        self.marker.update(import_id=import_id, conversations_imported=imported, batches_committed=batches)
        self._written = self.clock()
        self._job()
        self.event(f"live sync: batch {batches} committed; {imported} conversation(s) imported so far")


# --------------------------------------------------------------------------- listings


@dataclass(frozen=True)
class _Stored:
    updated_epoch: float | None
    live_update: float | None
    live_checked: str | None
    missing: bool
    project_id: str | None
    remote_membership: bool


def _stored_index(db: Database) -> dict[str, _Stored]:
    out: dict[str, _Stored] = {}
    for r in db.query(
        "SELECT id, updated_at, missing_in_source, current_project_id, membership_known, membership_source, "
        "json_extract(metadata, '$.live.update_time') AS lu, json_extract(metadata, '$.live.checked_at') AS lc "
        "FROM conversations"
    ):
        lu = r["lu"]
        out[r["id"]] = _Stored(_epoch(r["updated_at"]), float(lu) if isinstance(lu, int | float) else None,
                               r["lc"] if isinstance(r["lc"], str) else None, bool(r["missing_in_source"]),
                               r["current_project_id"],
                               bool(r["membership_known"]) and r["membership_source"] in REMOTE_MEMBERSHIP_SOURCES)
    return out


@dataclass
class Crawl:
    """What one run read: the listings, then which details were read, missing or skipped (ids only, no bodies)."""

    main: ScanResult = field(default_factory=ScanResult)
    archived: ScanResult | None = None
    archive_verdict: str = "disabled"  # disabled | plausible | filter_ignored | unknown_shape | unsupported | partial
    sidebar: ScanResult | None = None
    sidebar_unsupported: bool = False
    projects: dict[str, SidebarProject] = field(default_factory=dict)
    project_scans: dict[str, ScanResult] = field(default_factory=dict)
    project_unsupported: set[str] = field(default_factory=set)
    project_failed: dict[str, str] = field(default_factory=dict)  # project id -> issue code (403, shape, echo)
    fetched: set[str] = field(default_factory=set)  # validated details read in this run
    detail_missing: set[str] = field(default_factory=set)
    detail_failed: dict[str, str] = field(default_factory=dict)  # conversation id -> issue code (403, shape, echo)
    unstored: set[str] = field(default_factory=set)  # fetched details that could not be stored (an odd value)
    too_large: set[str] = field(default_factory=set)  # details over the response size limit (not read)
    projects_unstored: set[str] = field(default_factory=set)  # sidebar projects whose name could not be stored
    listings_done: bool = False  # every listing finished (else a hard stop ended them: counts are partial)
    selected: int = 0
    budget_exhausted: bool = False
    budget_limit: str | None = None  # what ended the details: "requests" | "deadline" (None: the listings)
    requests: int = 0

    def _scans(self) -> list[ScanResult]:
        return [self.main, *([self.archived] if self.archived else []), *self.project_scans.values()]

    @property
    def echo_details(self) -> set[str]:
        return {cid for cid, code in self.detail_failed.items() if code == "credential_echo"}

    @property
    def echo_conversations(self) -> set[str]:
        """Conversations skipped because a listing item or the detail contained the credential."""
        return {cid for s in self._scans() for cid in s.echo} | self.echo_details

    @property
    def echo_projects(self) -> set[str]:
        out = set(self.sidebar.echo) if self.sidebar is not None else set()
        return out | {pid for pid, code in self.project_failed.items() if code == "credential_echo"}

    def listed(self) -> dict[str, Listed]:
        """Every conversation listed in this run (newest listing copy per id), without echoing ones."""
        out: dict[str, Listed] = {}
        echo = {cid for s in self._scans() for cid in s.echo}
        for scan in self._scans():
            for cid, item in scan.items.items():
                if cid in echo:
                    continue
                prev = out.get(cid)
                if prev is None or (item.update_epoch is not None
                                    and (prev.update_epoch is None or item.update_epoch > prev.update_epoch)):
                    out[cid] = item
        return out

    @property
    def pending_details(self) -> int:
        return max(0, self.selected - len(self.fetched) - len(self.detail_missing) - len(self.detail_failed)
                   - len(self.too_large))

    def deferral(self, at: str) -> Deferral:
        """Failed objects (an unstored detail was fetched, yet failed) go last next time; the rest are cleared."""
        return Deferral(at, frozenset(self.fetched - self.unstored),
                        frozenset(self.detail_missing | set(self.detail_failed) | self.unstored | self.too_large),
                        frozenset(self.project_scans),
                        frozenset(self.project_unsupported | set(self.project_failed) | self.projects_unstored))


def _last(ids: list[str], deferred: dict[str, str]) -> list[str]:
    """`ids` in order, with the deferred ones moved to the end, oldest failure first."""
    return [i for i in ids if i not in deferred] + sorted((i for i in ids if i in deferred),
                                                          key=lambda i: (deferred[i], i))


def select_details(listed: dict[str, Listed], stored: dict[str, _Stored],
                   deferred: dict[str, str] | None = None) -> list[str]:
    """Detail fetch order: new, previously missing and changed conversations newest first (one order across the
    three, ties by id), then unversioned ones oldest-checked first; conversations whose detail failed in an earlier
    run (404, 403, odd shape, credential) come last, oldest failure first.

    A body is skipped only with comparable version evidence: the stored provider update time (full precision),
    else the stored `updated_at` (whole seconds, the importer's normalisation).
    """
    versioned: list[tuple[float, str]] = []
    unversioned: list[tuple[str, str]] = []
    for cid, item in listed.items():
        s = stored.get(cid)
        if item.update_epoch is None:
            unversioned.append(("" if s is None else s.live_checked or "", cid))
            continue
        key = -item.update_epoch
        if s is None or s.missing:
            versioned.append((key, cid))
        elif s.live_update is None and s.updated_epoch is None:
            unversioned.append((s.live_checked or "", cid))
        elif s.live_update is not None:
            if item.update_epoch > s.live_update:
                versioned.append((key, cid))
        elif int(item.update_epoch) > int(s.updated_epoch or 0):
            versioned.append((key, cid))
    queue = [c for _, c in sorted(versioned)] + [c for _, c in sorted(unversioned)]
    return _last(queue, deferred or {})


def _object_failure(e: LiveSyncError, operation: str) -> bool:
    """A failure of one conversation or one project listing (skip it), not of the run."""
    return e.operation == operation and e.code in OBJECT_FAILURE_CODES


async def crawl(reader: ChatGPTReader, stored: dict[str, _Stored], settings: Settings,
                deferred: dict[str, Any] | None = None,
                on_page: Callable[[list[Listed]], None] | None = None, into: Crawl | None = None) -> Crawl:
    """The listings of one run, under the listing share of the request cap. Hard failures (`LiveSyncError` with a
    stop code) propagate: nothing is imported, but `into` (when given) keeps what was read before the stop.

    A 403, an unexpected shape or a credential echo on one project listing skips that project; `deferred` (the
    state's failed ids) moves earlier failures to the end. `on_page` sees every decoded listing page (progress).
    """
    cfg = settings.live_sync
    deferred = deferred or {}
    deferred_projects = deferred.get("projects") if isinstance(deferred.get("projects"), dict) else {}
    out = into if into is not None else Crawl()
    reserve = max(1, cfg.max_requests_per_run // DETAIL_RESERVE_SHARE)
    reader.cap = max(1, cfg.max_requests_per_run - reserve)
    try:
        out.main = await reader.scan_offset(on_page=on_page)
    except NotFoundError:
        raise LiveSyncError("upstream_changed", operation="list_conversations", http_status=404) from None
    out.budget_exhausted |= out.main.reason == "budget_exhausted"

    if cfg.include_archived and not out.budget_exhausted:
        try:
            out.archived = await reader.scan_offset(archived=True, on_page=on_page)
        except NotFoundError:
            out.archive_verdict = "unsupported"
        else:
            flags = {i.is_archived for i in out.archived.items.values()}
            if out.archived.reason == "budget_exhausted":
                out.budget_exhausted = True
                out.archive_verdict = "partial"
            elif False in flags:
                out.archive_verdict = "filter_ignored"  # a 200 that ignores the filter proves nothing
            elif None in flags:
                out.archive_verdict = "unknown_shape"
            else:
                out.archive_verdict = "plausible" if out.archived.clean else "partial"

    if not out.budget_exhausted:
        try:
            out.projects, out.sidebar = await reader.scan_sidebar(on_page=on_page)
        except NotFoundError:
            out.sidebar_unsupported = True
        else:
            out.budget_exhausted |= out.sidebar.reason == "budget_exhausted"

    evidence = {i.project_id for i in out.listed().values() if i.project_id}
    evidence |= {s.project_id for s in stored.values() if s.remote_membership and s.project_id}
    for pid in _last(sorted(set(out.projects) | evidence), deferred_projects):
        if out.budget_exhausted:
            break
        try:
            scan = await reader.scan_project(pid, on_page=on_page)
        except NotFoundError:
            out.project_unsupported.add(pid)
            continue
        except LiveSyncError as e:
            if not _object_failure(e, "list_project_conversations"):
                raise
            out.project_failed[pid] = e.code
            continue
        out.project_scans[pid] = scan
        out.budget_exhausted |= scan.reason == "budget_exhausted"

    reader.cap = cfg.max_requests_per_run
    out.requests = reader.requests
    out.listings_done = True
    return out


# --------------------------------------------------------------------------- evidence per conversation


def _merge_archived(values: list[bool | None]) -> bool | None:
    stated = {v for v in values if v is not None}
    return stated.pop() if len(stated) == 1 else None


class _Evidence:
    """The finished listings of one run, indexed once, turning each conversation into fresh facts on demand.

    A listing item's positive project id is evidence. Its null project is not (listings may send every key as
    null): it says "in no project" only when this run scanned the chat's last remotely known project to a proven
    end without it, or when project coverage is verified. A detail fetched in this run is evidence either way.
    Conflicts are kept out of plan verification. Run-wide counters accumulate as conversations are resolved (each
    once, whether in a batch, the first batch's listed-only observations or the final listed fallback).
    """

    def __init__(self, cr: Crawl, stored: dict[str, _Stored]):
        self.cr, self.stored = cr, stored
        self.listed = cr.listed()
        self.in_projects: dict[str, set[str]] = {}
        for pid, scan in cr.project_scans.items():
            for cid in scan.items:
                self.in_projects.setdefault(cid, set()).add(pid)
        self.exhaustive = (VERIFIED_PROJECT_COVERAGE and cr.sidebar is not None and cr.sidebar.clean
                           and not cr.project_unsupported and not cr.project_failed
                           and all(s.clean for s in cr.project_scans.values()))
        scans = [cr.main, *([cr.archived] if cr.archived else []), *cr.project_scans.values()]
        self.archived: dict[str, bool] = {}
        for cid in self.listed:
            v = _merge_archived([s.items[cid].is_archived for s in scans if cid in s.items])
            if v is not None:
                self.archived[cid] = v
        self.projects: dict[str, ProviderProject] = {
            p.id: ProviderProject(p.id, p.name, p.instructions) for p in cr.projects.values()}
        for pid in cr.project_scans:
            self.projects.setdefault(pid, ProviderProject(pid))
        self.names = {p.id: n for p in cr.projects.values() if (n := _clean_project_name(p.name))}
        self.membership: dict[str, str | None] = {}
        self.unverifiable: set[str] = set()
        self.discrepancies = 0
        self.ambiguous = 0
        self._done: dict[str, ProviderEvidence] = {}

    def _left_its_project(self, cid: str) -> bool:
        prev = self.stored.get(cid)
        if prev is None or not prev.remote_membership or prev.project_id is None:
            return False
        scan = self.cr.project_scans.get(prev.project_id)
        return scan is not None and scan.clean and cid not in scan.items

    def resolve(self, cid: str, detail: dict[str, Any] | None = None) -> ProviderEvidence:
        if cid in self._done:
            return self._done[cid]
        listed = self.listed
        explicit: tuple[bool, str | None] = (False, None)
        live_meta = None
        if detail is not None:
            pid, known, _ = project_membership(detail)
            explicit = (known, pid)
            raw = detail.get("update_time")
            live_meta = {"update_time": precise_epoch(raw) if raw is not None else None, "checked_at": utcnow()}
        if not explicit[0] and cid in listed and listed[cid].membership_known:
            item = listed[cid]
            if item.project_id is not None:
                explicit = (True, item.project_id)
            elif self.exhaustive or self._left_its_project(cid):
                explicit = (True, None)
        membership: tuple[bool, str | None] = (False, None)
        unverifiable = cid in self.unverifiable  # rejected before it was resolved
        positive = self.in_projects.get(cid, set())
        if len(positive) > 1:
            self.ambiguous += 1
            unverifiable = True  # conflicting project listings: keep previous facts, claim nothing
        elif positive:
            pid = next(iter(positive))
            membership = (True, pid)
            if explicit[0] and explicit[1] != pid:
                self.discrepancies += 1
                unverifiable = True
        elif explicit[0]:
            membership = explicit
            scan = self.cr.project_scans.get(explicit[1]) if explicit[1] else None
            if scan is not None and scan.clean:
                self.discrepancies += 1  # the project's own complete listing does not contain it
                unverifiable = True
        elif self.exhaustive:
            membership = (True, None)
        if membership[0]:
            self.membership[cid] = membership[1]
        if unverifiable:
            self.unverifiable.add(cid)
        ev = ProviderEvidence(membership, unverifiable, self.archived.get(cid), live_meta)
        self._done[cid] = ev
        return ev

    def reject(self, cid: str) -> None:
        """A detail that could not be stored: its listing evidence is still observed, but never verifies a plan item."""
        self.unverifiable.add(cid)
        if cid in self._done:
            self._done[cid] = replace(self._done[cid], unverifiable=True, live_meta=None)

    @property
    def fresh_ids(self) -> set[str]:
        return {cid for cid in self.membership if cid not in self.unverifiable}

    def anomalies(self) -> list[str]:
        cr = self.cr
        out: list[str] = []
        if not cr.main.clean:
            out.append(f"main conversation list did not reach a proven end ({cr.main.reason})")
        if cr.archive_verdict in ("filter_ignored", "unknown_shape", "unsupported", "partial"):
            out.append(f"archived conversation list: {cr.archive_verdict.replace('_', ' ')}")
        if cr.sidebar_unsupported:
            out.append("project sidebar is not supported: project names and empty projects are unavailable")
        elif cr.sidebar is not None and not cr.sidebar.clean:
            out.append(f"project sidebar did not reach a proven end ({cr.sidebar.reason})")
        if cr.project_unsupported:
            out.append(f"{len(cr.project_unsupported)} project conversation list(s) not supported")
        failed_projects = sum(1 for code in cr.project_failed.values() if code != "credential_echo")
        if failed_projects:
            out.append(f"{failed_projects} project conversation list(s) could not be read (403 or an unexpected "
                       "shape); kept as they were, scanned last next time")
        unclean = sum(1 for s in cr.project_scans.values() if not s.clean)
        if unclean:
            out.append(f"{unclean} project conversation list(s) did not reach a proven end")
        if cr.detail_missing:
            out.append(f"{len(cr.detail_missing)} listed conversation(s) could not be read (404); kept as they were")
        failed_details = sum(1 for code in cr.detail_failed.values() if code != "credential_echo")
        if failed_details:
            out.append(f"{failed_details} listed conversation(s) could not be read (403 or an unexpected shape); "
                       "kept as they were, retried last next time")
        if cr.too_large:
            out.append(f"{len(cr.too_large)} listed conversation(s) are over the response size limit and were not "
                       "read; kept as they were, retried last next time (import an export to update them)")
        if cr.unstored:
            out.append(f"{len(cr.unstored)} fetched conversation(s) could not be stored (an unexpected value in the "
                       "detail); kept as they were, retried last next time")
        if cr.projects_unstored:
            out.append(f"{len(cr.projects_unstored)} project name(s) or instructions could not be stored (an "
                       "unexpected value); kept as they were")
        if self.echo:
            out.append(f"{len(cr.echo_conversations)} conversation(s) and {len(cr.echo_projects)} project(s) "
                       "contain the configured ChatGPT credential and were skipped, not stored: remove it from "
                       "the chat or project, or rotate the credential")
        if self.discrepancies:
            out.append(f"{self.discrepancies} conversation(s) with conflicting project evidence; listing preferred, "
                       "excluded from plan verification")
        if self.ambiguous:
            out.append(f"{self.ambiguous} conversation(s) listed in more than one project; previous membership kept")
        return out

    @property
    def echo(self) -> int:
        """Conversations and projects skipped because they contained the credential."""
        return len(self.cr.echo_conversations) + len(self.cr.echo_projects)

    def complete(self, anomalies: list[str]) -> bool:
        cr = self.cr
        return (VERIFIED_INVENTORY_COVERAGE and not anomalies and not cr.budget_exhausted
                and cr.archive_verdict == "plausible" and cr.sidebar is not None and cr.sidebar.clean)

    def warnings(self, anomalies: list[str], stop: LiveSyncError | None) -> list[str]:
        cr = self.cr
        out = list(anomalies)
        listing_scans = [cr.main, cr.archived, cr.sidebar, *cr.project_scans.values()]
        if any(s is not None and s.reason == "budget_exhausted" for s in listing_scans):
            out.append("listing pages alone used up their share of the request budget: raise "
                       "ORGANIZER_LIVE_SYNC_MAX_REQUESTS_PER_RUN or import an export; this run is not a full sync")
        if cr.budget_exhausted:
            what = {"requests": "request budget used up (ORGANIZER_LIVE_SYNC_MAX_REQUESTS_PER_RUN)",
                    "deadline": "fetch time limit reached (live_sync.fetch_deadline_seconds)"}.get(
                cr.budget_limit or "", "request or time budget used up")
            out.append(f"{what}: {cr.pending_details} selected conversation(s) not fetched yet")
        if stop is not None:
            out.append(f"stopped early ({stop.code}): {cr.pending_details} selected conversation(s) not fetched "
                       "yet; what was read is kept")
        return out


def _checkpoint(cr: Crawl, listed: dict[str, Listed]) -> dict[str, Any]:
    newest = max((i.update_epoch for i in listed.values() if i.update_epoch is not None), default=None)
    return {"main_pages": cr.main.pages, "main_last_offset": cr.main.last_offset,
            "high_water": _iso(newest) if newest is not None else None, "archive": cr.archive_verdict,
            "projects_scanned": len(cr.project_scans), "pending_details": cr.pending_details}


# --------------------------------------------------------------------------- details and write batches


class _WriteFailed(Exception):
    """A write batch or the final import failed locally (the database, not ChatGPT)."""

    def __init__(self, error: Exception):
        super().__init__(type(error).__name__)
        self.error = error


@dataclass
class _Outcome:
    cr: Crawl | None = None
    ev: _Evidence | None = None
    writer: ProviderWriter | None = None
    stop: LiveSyncError | None = None  # a hard upstream stop (listings or details)
    busy: bool = False  # the import lock was taken or the listing baseline went stale: no detail was requested
    result: ImportResult | None = None  # the finalized import (one snapshot)
    write_error: Exception | None = None  # a local batch / finalize failure
    anomalies: list[str] = field(default_factory=list)
    retry_floor: float | None = None  # the cooldown captured at a terminal 429 (already persisted)


def _fail_writer(writer: ProviderWriter, error: Exception) -> None:
    """Best effort: a failure to mark the import failed must not lose the run's stop, cooldown or summary."""
    try:
        writer.fail(error)
    except Exception as e:  # noqa: BLE001 - recovery marks the row interrupted later
        log.error("live sync could not mark its import failed", extra={"error_type": type(e).__name__})


async def _live_run(db: Database, reader: ChatGPTReader, settings: Settings, prog: _Progress, *, baseline: str | None,
                    stored: dict[str, _Stored], deferred: dict[str, Any] | None, run_id: str, started: str,
                    actor: str, out: _Outcome) -> _Outcome:
    """Listings, then (under one import lock acquisition) details, write batches and the final import.

    Runs on one thread and event loop: the reader's client, the lock owner and the thread-local connection. `out`
    is the caller's: a known stop stays visible to it even when something unexpected raises afterwards.
    """
    out.cr = cr = Crawl()
    try:
        await crawl(reader, stored, settings, deferred, on_page=prog.page, into=cr)
    except LiveSyncError as e:
        out.stop = e
        return out
    try:
        with import_lock(db):
            writer = ProviderWriter(db, run_id=run_id, actor=actor, observed_at=started)
            writer.open(baseline)
            out.writer = writer
            if db.path != ":memory:":  # a shared in-memory connection cannot serve a second thread
                prog.worker = PreviewWorker(db, settings, live_run_id=run_id,
                                            max_batches=settings.live_sync.max_requests_per_run)
            try:
                await _details(db, reader, settings, prog, cr, writer, out, deferred)
            except _WriteFailed as wf:  # the worker keeps the committed batches; the caller drains it
                log.error("live sync import failed", extra={"error_type": type(wf.error).__name__})
                _capture_cooldown(db, out, prog.wall)
                _fail_writer(writer, wf.error)
                out.write_error = wf.error
            except Exception as e:
                _abandon_worker(prog)
                _fail_writer(writer, e)
                raise
            except BaseException:
                _abandon_worker(prog)
                raise
    except ImportBusy:
        if out.writer is not None:
            raise
        out.busy = True
    return out


async def _details(db: Database, reader: ChatGPTReader, settings: Settings, prog: _Progress, cr: Crawl,
                   writer: ProviderWriter, out: _Outcome, deferred: dict[str, Any] | None) -> None:
    cfg = settings.live_sync
    deferred_convs = (deferred or {}).get("conversations")
    deferred_convs = deferred_convs if isinstance(deferred_convs, dict) else {}
    out.ev = ev = _Evidence(cr, _stored_index(db))  # refreshed under the lock: committed rows count as stored
    prog.listed(len(ev.listed))
    queue = select_details(ev.listed, ev.stored, deferred_convs)
    cr.selected = len(queue)
    prog.stage("fetch", details_total=len(queue))
    queued = set(queue)
    never_selected = [cid for cid in sorted(ev.listed) if cid not in queued]
    first = True  # project metadata and never-selected observations go with the first batch
    buffer: list[tuple[dict[str, Any], ProviderEvidence]] = []
    staged = 0
    unstored_streak = 0  # fresh details in a row the writer rejected (no detail of their batches was stored)
    # Before the first accepted detail each usable detail is flushed on its own. Those single flushes stand in for
    # one ordinary batch, judged once `batch_size` details are in it (details, rejected, fresh rejected), so they
    # never reach OBJECT_FAILURE_LIMIT sooner than whole batches would.
    head = [0, 0, 0]

    def judge(n: int, rejected: int, fresh: int) -> None:
        nonlocal unstored_streak
        unstored_streak = unstored_streak + fresh if rejected == n else 0
        if unstored_streak >= OBJECT_FAILURE_LIMIT and out.stop is None:
            out.stop = SchemaError("get_conversation")  # systematic: every detail has a value we cannot store

    def settle_head() -> None:
        if head[0]:
            judge(*head)
            head[:] = [0, 0, 0]

    def flush() -> None:
        nonlocal first, buffer, staged
        details = buffer
        heading = writer.imported == 0
        listed = [(cid, ev.resolve(cid)) for cid in never_selected] if first else []
        projects = list(ev.projects.values()) if first else []
        if not details and not listed and not projects:
            return
        try:
            accepted = writer.flush(details=details, listed=listed, projects=projects, publish=prog.publish_commit)
        except Exception as e:
            raise _WriteFailed(e) from None
        first, buffer, staged = False, [], 0
        for cid in writer.rejected:
            cr.unstored.add(cid)
            ev.reject(cid)
        for pid in writer.rejected_projects:
            cr.projects_unstored.add(pid)
            ev.names.pop(pid, None)
        fresh = sum(1 for cid in writer.rejected if cid not in deferred_convs)
        if heading and details and not accepted:
            head[0], head[1], head[2] = head[0] + len(details), head[1] + len(writer.rejected), head[2] + fresh
            if head[0] >= cfg.batch_size:
                settle_head()
        else:
            head[:] = [0, 0, 0]  # an accepted detail: the batch it stands in for was not all rejected
            judge(len(details), len(writer.rejected), fresh)
        assert writer.import_id is not None
        prog.committed(writer.import_id, writer.imported, writer.batches)
        if accepted and prog.worker is not None:  # after the commit, never inside its transaction
            prog.worker.submit(accepted, writer.import_id)

    streak = 0
    for cid in queue:
        if out.stop is not None:  # a flush found every detail unstorable
            break
        try:
            obj = await reader.conversation(cid)
        except ResponseTooLarge:
            cr.too_large.add(cid)  # skipped and deferred; the request budget is intact
            prog.attempt()
            continue
        except BudgetExhausted as e:
            cr.budget_exhausted, cr.budget_limit = True, e.limit
            break
        except NotFoundError:
            cr.detail_missing.add(cid)  # listed, then gone: an incompleteness warning, never deletion evidence
            prog.attempt()
            continue
        except LiveSyncError as e:
            if not _object_failure(e, "get_conversation"):
                out.stop = e
                break
            cr.detail_failed[cid] = e.code
            prog.attempt()
            if cid not in deferred_convs and e.code != "credential_echo":
                streak += 1
                if streak >= OBJECT_FAILURE_LIMIT:
                    out.stop = e
                    break
            continue
        cr.fetched.add(cid)
        try:
            evidence = ev.resolve(cid, obj)
        except OBJECT_WRITE_ERRORS as e:  # an odd value in a validated detail: skip and defer it, never the run
            log.warning("live sync skipped a detail it could not use", extra={"error_type": type(e).__name__})
            cr.unstored.add(cid)
            ev.reject(cid)
            prog.attempt(fetched=True)
            if cid not in deferred_convs:
                streak += 1
                if streak >= OBJECT_FAILURE_LIMIT:
                    out.stop = SchemaError("get_conversation")
                    break
            continue
        streak = 0
        size = reader.last_detail_bytes
        if buffer and staged + size > cfg.max_staged_bytes:
            flush()
        buffer.append((obj, evidence))
        staged += size
        prog.attempt(fetched=True)
        # Until the writer has accepted one detail, every usable detail is committed at once, so the first chat
        # is published (and previewed) without waiting for a whole batch.
        if len(buffer) >= cfg.batch_size or writer.imported == 0:
            flush()
    cr.requests = reader.requests
    _capture_cooldown(db, out, prog.wall)
    if out.stop is not None and not buffer and writer.batches == 0:
        return  # a hard stop before anything validated: publish nothing (not even listing metadata)
    settle_head()  # the run ended inside the batch the single flushes stood in for: its tail
    flush()
    await reader.aclose()  # no request after the last fetch
    prog.stage("import")
    # Selected conversations no batch wrote (unfetched, 404, skipped, unstorable): their listing evidence only, never
    # a detail that echoed the credential (carried forward instead). Resolved before the anomalies are counted.
    skip = cr.echo_details | set(never_selected) | set(writer.run.status_by_id)
    fallback = [(cid, ev.resolve(cid)) for cid in queue if cid not in skip]
    out.anomalies = ev.anomalies()
    try:
        out.result = writer.finalize(listed=fallback, warnings=ev.warnings(out.anomalies, out.stop),
                                     complete=ev.complete(out.anomalies) and out.stop is None)
    except Exception as e:
        raise _WriteFailed(e) from None


def _capture_cooldown(db: Database, out: _Outcome, wall: Callable[[], float]) -> None:
    """Fix the cooldown at the terminal 429 itself and persist it now (never shortening a stored one): the local
    work that follows (the final import, the preview drain) must not push it later."""
    if out.stop is None or out.stop.code != "rate_limited" or out.retry_floor is not None:
        return
    floor, _ = _stop_effects(out.stop, wall)
    assert floor is not None
    out.retry_floor = floor

    def cool(state: dict[str, Any]) -> None:
        state["retry_at"] = _iso(max(floor, _parse_iso(state.get("retry_at")) or 0.0))

    try:
        _update_state(db, cool)
    except Exception as e:  # noqa: BLE001 - the terminal summary records the same cooldown again
        log.error("live sync could not store its cooldown early", extra={"error_type": type(e).__name__})


async def _drain(prog: _Progress) -> None:
    """Close the preview queue and wait for the worker, keeping the heartbeat and the classified count current.

    After DRAIN_LIMIT_SECONDS the batches not started are dropped; DRAIN_GRACE_SECONDS later the run goes on
    without the batch still running (the pipeline guard keeps it apart from the ordinary pass), and counts it and
    any other batch it never heard back from as dropped.
    """
    worker = prog.worker
    if worker is None:
        return
    worker.close()
    start = last = time.monotonic()
    cancelled_at: float | None = None
    gave_up = False
    while not worker.join(0):
        await asyncio.sleep(DRAIN_POLL_SECONDS)
        now = time.monotonic()
        if prog.absorb() or now - last >= DRAIN_HEARTBEAT_SECONDS:
            prog.tick(force=True)
            last = now
        if cancelled_at is None and now - start >= DRAIN_LIMIT_SECONDS:
            log.warning("live preview drain is taking too long; dropping the batches not started")
            worker.cancel()
            cancelled_at = now
        elif cancelled_at is not None and now - cancelled_at >= DRAIN_GRACE_SECONDS:
            log.warning("live preview worker is still busy; finishing the run without it")
            gave_up = True
            break
    prog.absorb()
    if gave_up:
        prog.preview_dropped += max(0, worker.submitted - worker.collected)
    prog.tick(force=True)
    prog.worker = None


def _settle_previews(db: Database, out: dict[str, Any], prog: _Progress, run_id: str) -> None:
    """After the run's summary, cooldown and pause are stored: wait for the preview worker (bounded), add its
    warnings to the import result, then clear the run's marker. A kill here loses previews only."""
    if prog.worker is None:
        return
    prog.draining = True
    try:
        try:
            if prog.marker.get("stage") != "verify":  # every drain reports `verify`, also when nothing landed
                prog.stage("verify")
            prog.event("live sync: finishing the live classification previews")
            _run_async(_drain(prog))
        except Exception as e:  # noqa: BLE001 - the run is recorded; the full pass classifies what is left
            log.error("live preview drain failed", extra={"error_type": type(e).__name__})
            _abandon_worker(prog)
        except BaseException:  # Ctrl-C or exit during a CLI drain: drop the queue, then clear the marker below
            _abandon_worker(prog)
            raise
        warnings = prog.preview_warnings()
        if warnings and out["import"] is not None:
            out["import"]["warnings"] = [*out["import"]["warnings"], *warnings]
    finally:
        try:
            _clear_marker(db, run_id)
        except Exception as e:  # noqa: BLE001 - a stale marker expires with its heartbeat
            log.error("live sync could not clear its progress marker", extra={"error_type": type(e).__name__})


def _abandon_worker(prog: _Progress) -> None:
    """After an unexpected error: drop queued batches and let the running one finish on its own."""
    worker = prog.worker
    if worker is None:
        return
    prog.worker = None
    worker.cancel()
    worker.join(1.0)


# --------------------------------------------------------------------------- one run


@dataclass
class _Counter:
    requests: int = 0


def _run_async(coro: Any) -> Any:
    from ..services import await_result

    return await_result(coro)


class LiveSyncCrashed(RuntimeError):
    """An unexpected error inside a live sync or probe. Fixed message: the original text may carry upstream data."""


def _contained(what: str, e: Exception) -> LiveSyncCrashed:
    log.error(f"{what} failed unexpectedly", extra={"error_type": type(e).__name__})
    return LiveSyncCrashed(f"{what} failed unexpectedly ({type(e).__name__}); no snapshot was published")


def run_live_sync(db: Database, settings: Settings, *, actor: str, unattended: bool = False,
                  progress: Progress = None, transport: httpx.AsyncBaseTransport | None = None, env: Any = None,
                  clock: Callable[[], float] | None = None, sleep: Any = None,
                  wall: Callable[[], float] | None = None, job_id: str | None = None, job_kind: str | None = None,
                  on_stage: OnStage = None, events: Events = None) -> dict[str, Any]:
    """One live sync run. Returns `{"summary": RunSummary | None, "skipped": reason | None, "import",
    "verification", "landed": bool}`. Never raises for upstream problems: they become the summary's `issue`.

    `job_id` / `job_kind` (None for the CLI) go into the `running` progress; `progress` gets this step's 0..1
    fraction and a count-only message, `on_stage` the stage (`list`, `fetch`, `import`, `verify`), `events`
    significant count-only lines (stage changes, committed batches, retry waits) for the CLI.
    """
    import time

    wall = wall or time.time
    cfg = settings.live_sync
    out: dict[str, Any] = {"summary": None, "skipped": None, "import": None, "verification": None, "landed": False}

    state = load_state(db)
    retry_at, _ = cooldown(db, now=wall())
    if unattended and state.get("paused"):
        out["skipped"] = "paused"
        return out
    if unattended and retry_at is not None:
        out["skipped"] = "rate_limited"
        return out
    started = utcnow()
    if retry_at is not None:
        if active_live_run_id(db, now=wall()) is not None:
            # The run that set the cooldown is still finishing (its preview drain): it is busy, not this attempt's
            # summary to replace.
            out["summary"] = summary(started, "busy", issue=_issue("busy"))
            db.audit(actor, "live_sync.run", "sync", STATE_ID, dict(out["summary"]))
            return out
        out["summary"] = summary(started, "failed", issue=_issue("rate_limited"))
        record_run(db, out["summary"], actor=actor)
        return out
    if not unattended:
        _resume(db, actor)
    creds = load_credentials(env)
    if credential_problem(creds, cfg.auth_mode) is not None:
        out["summary"] = summary(started, "failed", issue=_issue("not_configured"))
        record_run(db, out["summary"], actor=actor)
        return out

    counter = _Counter()
    try:
        with outbound_lock(settings):
            if cooldown(db, now=wall())[0] is not None:  # a run that held the lock may have just set one
                if unattended:
                    out["skipped"] = "rate_limited"
                    return out
                out["summary"] = summary(started, "failed", issue=_issue("rate_limited"))
                record_run(db, out["summary"], actor=actor)
                return out
            baseline = db.scalar("SELECT id FROM snapshots ORDER BY created_at DESC, rowid DESC LIMIT 1")
            stored = _stored_index(db)
            deferred = load_state(db).get("deferred")
            run_id = new_id("live")
            prog = _Progress(db, run_id=run_id, job_id=job_id, job_kind=job_kind, started_at=started, wall=wall,
                             clock=clock or time.monotonic, progress=progress, on_stage=on_stage, events=events,
                             ttl=heartbeat_ttl(cfg.request_timeout_seconds))
            prog.start()
            res = _Outcome()

            async def go() -> _Outcome:
                kw: dict[str, Any] = {"transport": transport, "wall": wall}
                if clock is not None:
                    kw["clock"] = clock
                if sleep is not None:
                    kw["sleep"] = sleep
                reader = ChatGPTReader(creds, cfg.auth_mode, cfg, **kw)
                reader.live_run = True
                try:
                    prog.attach(reader)
                    return await _live_run(db, reader, settings, prog, baseline=baseline, stored=stored,
                                           deferred=deferred if isinstance(deferred, dict) else None,
                                           run_id=run_id, started=started, actor=actor, out=res)
                finally:
                    counter.requests = reader.requests
                    await reader.aclose()

            try:
                _run_async(go())
                _finish(db, out, res, prog, actor=actor, started=started, run_id=run_id,
                        requests=counter.requests, wall=wall)
            except Exception as e:
                _abandon_worker(prog)
                _record_crash(db, res, actor=actor, started=started, run_id=run_id, requests=counter.requests,
                              wall=wall)
                raise _contained("live sync", e) from None
            except BaseException:
                _abandon_worker(prog)
                raise
            _settle_previews(db, out, prog, run_id)  # still under the outbound lock
    except LiveSyncBusy:
        # The lock holder is alive and writes its own summary: a contender never replaces `last_run`.
        out["summary"] = summary(started, "busy", issue=_issue("busy"))
        db.audit(actor, "live_sync.run", "sync", STATE_ID, dict(out["summary"]))
        return out
    return out


def _stop_effects(stop: LiveSyncError | None, wall: Callable[[], float],
                  floor: float | None = None) -> tuple[float | None, str | None]:
    """(cooldown until, pause code) a hard upstream stop leaves behind: at least 15 minutes after a 429, counted
    from the 429 itself when `floor` (captured then) is given."""
    if stop is None:
        return None, None
    retry_at = None
    if stop.code == "rate_limited":
        retry_at = floor if floor is not None else max(wall() + DEFAULT_COOLDOWN_SECONDS, stop.retry_at or 0.0)
    return retry_at, stop.code if stop.code in PAUSE_CODES else None


def _record_crash(db: Database, res: _Outcome, *, actor: str, started: str, run_id: str, requests: int,
                  wall: Callable[[], float]) -> None:
    """Best effort after an unexpected error: a known upstream stop still leaves its summary, cooldown and pause;
    otherwise only our marker is cleared."""
    try:
        if res.stop is None:
            _clear_marker(db, run_id)
            return
        retry_at, pause_code = _stop_effects(res.stop, wall, res.retry_floor)
        import_id = res.writer.import_id if res.writer is not None else None
        record_run(db, summary(started, "failed", requests=requests, import_id=import_id, issue=res.stop.issue()),
                   actor=actor, retry_at=retry_at, pause_code=pause_code, run_id=run_id)
    except Exception as e:  # noqa: BLE001 - the crash itself is what the caller reports
        log.error("live sync could not record its crash", extra={"error_type": type(e).__name__})


def _finish(db: Database, out: dict[str, Any], res: _Outcome, prog: _Progress, *, actor: str, started: str,
            run_id: str, requests: int, wall: Callable[[], float]) -> None:
    """Verification (import lock already released) and the run's terminal summary, under the outbound lock."""
    cr, ev, writer, stop = res.cr, res.ev, res.writer, res.stop
    listed = ev.listed if ev is not None else (cr.listed() if cr is not None else {})
    counts = {"requests": requests,
              "conversations_seen": len(listed) if cr is not None and cr.listings_done
              else prog.marker["conversations_seen"],
              "details_fetched": len(cr.fetched) if cr is not None else 0,
              "conversations_imported": writer.imported if writer is not None else 0,
              "projects_seen": len(ev.projects) if ev is not None else (
                  len(cr.projects) if cr is not None else 0)}
    deferral = cr.deferral(utcnow()) if cr is not None else None
    if stop is not None:
        log.warning("live sync stopped", extra={"code": stop.code, "operation": stop.operation,
                                                "http_status": stop.http_status})
    retry_at, pause_code = _stop_effects(stop, wall, res.retry_floor)
    # With preview batches still to drain, the marker stays (heartbeat, classified count) until they are done.
    terminal = {"actor": actor, "retry_at": retry_at, "pause_code": pause_code, "deferral": deferral,
                "run_id": None if prog.worker is not None else run_id}
    if res.busy:
        out["summary"] = summary(started, "busy", **counts, issue=_issue("busy"))
        record_run(db, out["summary"], **terminal)
        return
    if res.write_error is not None:
        out["summary"] = summary(started, "failed", **counts, issue=_issue("import_failed"),
                                 import_id=writer.import_id if writer is not None else None)
        record_run(db, out["summary"], **terminal)
        return
    if res.result is None:
        assert stop is not None
        out["summary"] = summary(started, "failed", **counts, issue=stop.issue())
        record_run(db, out["summary"], **terminal)
        return
    assert cr is not None and ev is not None
    result = res.result
    out["import"], out["landed"] = result, True
    prog.stage("verify")
    try:
        from ..execution.executor import verify_against_snapshot

        out["verification"] = verify_against_snapshot(
            db, result["snapshot_id"], actor=actor, conversation_ids=ev.fresh_ids,
            provider_names=ev.names, observed_at=started)
    except Exception as e:  # noqa: BLE001 - verification problems must not lose the import
        out["verification"] = {"error": type(e).__name__}
    if ev.names:
        from ..services import _retire_stale_names

        try:
            _retire_stale_names(db, list(ev.names))
        except Exception as e:  # noqa: BLE001 - name proposals are retired again next run; the summary must land
            log.error("retiring stale name proposals failed", extra={"error_type": type(e).__name__})
    issue = None
    if stop is not None:
        issue = stop.issue()  # the owner has to act on a hard stop first; what was read is kept
    elif ev.echo:
        issue = _issue("credential_echo")  # the owner has to act: say it before budget or coverage
    elif cr.budget_exhausted:
        issue = _issue("budget_exhausted")
    elif res.anomalies:
        issue = _issue("coverage_unverified")
    out["summary"] = summary(started, "partial" if issue else "succeeded", **counts,
                             inventory_complete=bool(result["stats"].get("export_complete")),
                             import_id=result["import_id"], snapshot_id=result["snapshot_id"], issue=issue)
    record_run(db, out["summary"], checkpoint=_checkpoint(cr, listed), **terminal)


def mark_pipeline_failed(db: Database, run: dict[str, Any], *, actor: str) -> dict[str, Any]:
    """The import landed but the pipeline after it failed: say so in the run summary.

    A primary upstream stop (e.g. `rate_limited`) stays the issue; the pipeline failure is then reported only in
    the job / pipeline error. Never replaces the summary of a newer run.
    """
    issue = run.get("issue") if (run.get("issue") or {}).get("code") in STOP_CODES else _issue("pipeline_failed")
    run = {**run, "status": "partial", "finished_at": utcnow(), "issue": issue}
    record_run(db, run, actor=actor, if_import_id=run.get("import_id"))
    return run


def run_live_ingest(db: Database, settings: Settings, *, actor: str, progress: Progress = None,
                    on_stage: OnStage = None, **kw: Any) -> dict[str, Any]:
    """`Sync now`: the live step and, when it imported something, the incremental pipeline (no inbox scan).

    The live step gets 0-65 % of the job's progress, the pipeline the rest; `on_stage` sees both stage sequences.
    """
    from ..pipeline import run_pipeline

    res = run_live_sync(db, settings, actor=actor, unattended=False,
                        progress=(lambda f, m: progress(0.65 * f, m)) if progress else None, on_stage=on_stage, **kw)
    out: dict[str, Any] = {"live_sync": res["summary"], "import": res["import"], "verification": res["verification"],
                           "pipeline": None}
    if res["landed"]:
        try:
            out["pipeline"] = run_pipeline(db, settings, only_changed=True, actor=actor, on_stage=on_stage,
                                           progress=(lambda f, m: progress(0.65 + 0.35 * f, m)) if progress else None)
        except Exception as e:  # noqa: BLE001 - the import stays; the summary says processing failed
            log.error("pipeline after live sync failed", extra={"error_type": type(e).__name__})
            out["live_sync"] = mark_pipeline_failed(db, res["summary"], actor=actor)
            out["pipeline"] = {"error": type(e).__name__}
    if progress is not None:
        progress(1.0, "done")
    return out


# --------------------------------------------------------------------------- P0 probe


def _row(op: str, ok: bool | None = None, http_status: int | None = None, auth_mode_used: str | None = None,
         schema_ok: bool | None = None, reason: str | None = None) -> dict[str, Any]:
    return {"operation": op, "ok": ok, "http_status": http_status, "auth_mode_used": auth_mode_used,
            "schema_ok": schema_ok, "reason": reason}


async def probe(reader: ChatGPTReader, *, include_archived: bool) -> tuple[list[dict[str, Any]], float | None]:
    """At most one first page per listing and one detail. Returns (rows, retry_at) — no ids, titles or bodies.

    Sample ids come only from validated results of this run (never an item that echoed the credential); without
    one the row says `no_sample`. Any failure of the session exchange ends the probe: no data request can be sent
    without it, so the remaining rows are `stopped` and the exchange is never retried.
    """
    rows: dict[str, dict[str, Any]] = {}
    stop: dict[str, Any] = {"stopped": False, "retry_at": None}

    async def attempt(op: str, fn: Callable[[], Any], used: str | None) -> Any:
        if stop["stopped"]:
            rows[op] = _row(op, reason="stopped")
            return None
        try:
            res = await fn()
        except BudgetExhausted:
            rows[op] = _row(op, reason="budget_exhausted")
            stop["stopped"] = True
        except LiveSyncError as e:
            if e.operation == "session_exchange":
                schema_ok = False if e.code == "upstream_changed" and e.http_status == 200 else None
                rows["session_exchange"] = _row("session_exchange", False, e.http_status, "cookie_exchange",
                                                schema_ok, e.code)
                if op != "session_exchange":
                    rows[op] = _row(op, reason="stopped")
                stop["stopped"] = True
                stop["retry_at"] = e.retry_at or stop["retry_at"]
            elif isinstance(e, SchemaError):
                rows[op] = _row(op, False, e.http_status, used, False, "upstream_changed")
            else:
                rows[op] = _row(op, False, e.http_status, used, None, e.code)
                if e.code in STOP_CODES:
                    stop["stopped"] = True
                    stop["retry_at"] = e.retry_at or stop["retry_at"]
        except NotFoundError:
            rows[op] = _row(op, False, 404, used, None, "unsupported")
        else:
            rows[op] = _row(op, True, 200, used, True, None)
            return res
        return None

    def first(items: Any) -> str | None:
        return next((i.id for i in items[0] if not i.echo), None) if items else None

    data_used = reader.auth.used
    if await attempt("session_exchange", reader.exchange_session, "cookie_exchange") is False:
        rows["session_exchange"] = _row("session_exchange", reason="not_used")
    main = await attempt("list_conversations", lambda: reader.conversations_page(0, 1), data_used)
    sample_cid = first(main)
    sidebar = await attempt("list_projects", lambda: reader.sidebar_page(None), data_used)
    sample_pid = first(sidebar)
    if sample_pid is not None:
        pconv = await attempt("list_project_conversations",
                              lambda: reader.project_conversations_page(sample_pid, "0"), data_used)
        if sample_cid is None:
            sample_cid = first(pconv)
    elif not stop["stopped"]:
        rows["list_project_conversations"] = _row("list_project_conversations", reason="no_sample")
    else:
        rows["list_project_conversations"] = _row("list_project_conversations", reason="stopped")
    if sample_cid is not None:
        await attempt("get_conversation", lambda: reader.conversation(sample_cid), data_used)
    else:
        rows["get_conversation"] = _row("get_conversation", reason="stopped" if stop["stopped"] else "no_sample")
    if include_archived:
        await attempt("list_archived_conversations", lambda: reader.conversations_page(0, 1, archived=True),
                      data_used)
    else:
        rows["list_archived_conversations"] = _row("list_archived_conversations", reason="disabled")
    return [rows.get(op, _row(op, reason="stopped")) for op in OPERATIONS], stop["retry_at"]


def run_probe(db: Database, settings: Settings, mode: AuthMode, *, actor: str,
              transport: httpx.AsyncBaseTransport | None = None, env: Any = None,
              clock: Callable[[], float] | None = None, sleep: Any = None,
              wall: Callable[[], float] | None = None) -> dict[str, Any]:
    """Check the connection for one auth mode and persist the sanitized receipt (latest per mode).

    Raises `services.Conflict` without credentials for `mode` or while another run is active, and
    `services.CoolingDown` during a rate-limit cooldown. Works while live sync imports are disabled.
    """
    import time

    from ..services import Conflict, CoolingDown

    wall = wall or time.time
    if mode not in AUTH_MODES:
        raise Conflict("unknown auth mode")
    creds = load_credentials(env)
    if (problem := credential_problem(creds, mode)) is not None:
        raise Conflict(str(problem))
    retry_at, left = cooldown(db, now=wall())
    if retry_at is not None:
        raise CoolingDown("ChatGPT rate-limited earlier requests; wait for the cooldown", left, retry_at)
    counter = _Counter()
    try:
        with outbound_lock(settings):
            retry_at, left = cooldown(db, now=wall())  # a run that held the lock may have just set one
            if retry_at is not None:
                raise CoolingDown("ChatGPT rate-limited earlier requests; wait for the cooldown", left, retry_at)

            async def go() -> tuple[list[dict[str, Any]], float | None]:
                kw: dict[str, Any] = {"transport": transport, "wall": wall}
                if clock is not None:
                    kw["clock"] = clock
                if sleep is not None:
                    kw["sleep"] = sleep
                reader = ChatGPTReader(creds, mode, settings.live_sync, **kw)
                reader.cap = PROBE_MAX_REQUESTS
                try:
                    return await probe(reader, include_archived=settings.live_sync.include_archived)
                finally:
                    counter.requests = reader.requests
                    await reader.aclose()

            try:
                rows, rate_retry = _run_async(go())
            except Exception as e:
                raise _contained("connection check", e) from None
            report = {"checked_at": utcnow(), "auth_mode": mode, "rows": rows, "requests": counter.requests}
            with db.tx() as c:
                c.execute(
                    "INSERT INTO sync_state (id, last_sync_at, cursor, status, details) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET last_sync_at = excluded.last_sync_at, status = excluded.status, "
                    "details = excluded.details",
                    (PROBE_STATE_PREFIX + mode, report["checked_at"], None,
                     "ok" if all(r["ok"] is not False for r in rows) else "failed", dumps(report)),
                )
            if rate_retry is not None:  # the shared cooldown: never under 15 minutes, never shortened
                floor = max(wall() + DEFAULT_COOLDOWN_SECONDS, rate_retry)

                def cool(state: dict[str, Any]) -> None:
                    state["retry_at"] = _iso(max(floor, _parse_iso(state.get("retry_at")) or 0.0))

                _update_state(db, cool)
    except LiveSyncBusy as e:
        raise Conflict(str(e)) from None
    db.audit(actor, "live_sync.probe", "sync", PROBE_STATE_PREFIX + mode,
             {"rows": [{k: r[k] for k in ("operation", "ok", "http_status", "reason")} for r in rows],
              "requests": counter.requests})
    return report
