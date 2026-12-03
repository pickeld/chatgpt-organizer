"""Read-only ChatGPT live sync: fetch with `integrations.chatgpt_reader`, import with the shared importer.

One run (`run_live_sync`):

1. Gates: an unattended run (the scheduler) is skipped while a cooldown is active or after an auth / access /
   schema failure paused it; an explicit run (`Sync now`, `organizer sync`) clears the pause. Credentials are read
   now, never cached across runs.
2. Fetch **outside** the import lock, one request at a time, under the request / time / size budget: main list,
   archived list (if enabled), project sidebar, each project's conversation list, then the selected details
   (new, changed, previously missing, then unversioned rows oldest-checked first).
3. Import **under** the import lock (`export_importer.import_conversations`), atomically. A snapshot published
   by another import during the crawl rejects the run (stale baseline). Hard fetch failures publish nothing.
4. Verify plan items with fresh evidence only (memberships observed without conflict, observed provider names,
   nothing marked after the crawl started).

`sync_state` row `chatgpt_live` keeps `last_run` (a `RunSummary`), the last successful run and its checkpoint,
the cooldown (`retry_at`), the pause and `deferred` (ids of conversations / project listings that failed, retried
last). Every change is one read-modify-write transaction. Rows `chatgpt_probe:<mode>` keep the latest sanitized
probe receipt per auth mode. Nothing here stores a credential, an email, a title, instructions, a body or a cursor.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from ..config import Settings
from ..integrations.chatgpt_auth import AUTH_MODES, AuthMode, credential_problem, load_credentials
from ..integrations.chatgpt_reader import (
    OBJECT_FAILURE_CODES,
    OPERATIONS,
    PAUSE_CODES,
    STOP_CODES,
    BudgetExhausted,
    ChatGPTReader,
    Listed,
    LiveSyncError,
    NotFoundError,
    ScanResult,
    SchemaError,
    SidebarProject,
    precise_epoch,
)
from ..integrations.export_importer import (
    REMOTE_MEMBERSHIP_SOURCES,
    ImportBusy,
    ProviderBatch,
    ProviderProject,
    _clean_project_name,
    _epoch,
    import_conversations,
    project_membership,
)
from ..storage.db import Database, dumps, loads, new_id, utcnow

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

Progress = Callable[[float, str], None] | None


class LiveSyncBusy(RuntimeError):
    """Another live sync or probe for this data directory is running (server job or CLI)."""


# --------------------------------------------------------------------------- outbound lock

_OUT_GUARD = threading.Lock()
_OUT_HELD: set[str] = set()


@contextmanager
def outbound_lock(settings: Settings) -> Iterator[None]:
    """At most one outbound ChatGPT run (sync or probe) per data directory, across threads and processes.

    Separate from the import lock: a long fetch must never block an export upload.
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


def live_sync_status(db: Database, settings: Settings, *, env: Any = None, now: float | None = None) -> dict[str, Any]:
    """`LiveSyncStatus` (docs/API.md). Local state only: never contacts ChatGPT, never shows a credential."""
    cfg = settings.live_sync
    creds = load_credentials(env)
    state = load_state(db)
    retry_at, _ = cooldown(db, now=now if now is not None else datetime.now(UTC).timestamp())
    return {
        "enabled": cfg.enabled,
        "configured": creds.configured(cfg.auth_mode),
        "auth_mode": cfg.auth_mode,
        "probe_modes": creds.modes(),
        "last_run": state.get("last_run"),
        "retry_at": retry_at,
        "last_probe": {m: last_probe(db, m) for m in AUTH_MODES},
        "paused": bool(state.get("paused")),
    }


def summary(started_at: str, status: str, *, requests: int = 0, inventory_complete: bool = False,
            conversations_seen: int = 0, details_fetched: int = 0, projects_seen: int = 0,
            import_id: str | None = None, snapshot_id: str | None = None,
            issue: dict[str, Any] | None = None) -> dict[str, Any]:
    """A `RunSummary` (docs/API.md): counts, ids and an allowlisted issue. No upstream text."""
    return {"started_at": started_at, "finished_at": utcnow(), "status": status,
            "inventory_complete": inventory_complete, "requests": requests,
            "conversations_seen": conversations_seen, "details_fetched": details_fetched,
            "projects_seen": projects_seen, "import_id": import_id, "snapshot_id": snapshot_id, "issue": issue}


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
               deferral: Deferral | None = None) -> None:
    def change(state: dict[str, Any]) -> str:
        state["last_run"] = run
        if run["status"] in ("succeeded", "partial") and run["import_id"]:
            state["last_success"] = run
            if checkpoint is not None:
                state["checkpoint"] = checkpoint  # a later failed attempt keeps this one
        if retry_at is not None:
            state["retry_at"] = _iso(retry_at)
        if pause_code is not None:
            state["paused"], state["pause_code"] = True, pause_code
        if deferral is not None:
            deferral.apply(state)
        return str(run["status"])

    _update_state(db, change)
    db.audit(actor, "live_sync.run", "sync", STATE_ID, {k: v for k, v in run.items()})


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


# --------------------------------------------------------------------------- crawl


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
    main: ScanResult = field(default_factory=ScanResult)
    archived: ScanResult | None = None
    archive_verdict: str = "disabled"  # disabled | plausible | filter_ignored | unknown_shape | unsupported | partial
    sidebar: ScanResult | None = None
    sidebar_unsupported: bool = False
    projects: dict[str, SidebarProject] = field(default_factory=dict)
    project_scans: dict[str, ScanResult] = field(default_factory=dict)
    project_unsupported: set[str] = field(default_factory=set)
    project_failed: dict[str, str] = field(default_factory=dict)  # project id -> issue code (403, shape, echo)
    details: dict[str, dict[str, Any]] = field(default_factory=dict)
    detail_missing: set[str] = field(default_factory=set)
    detail_failed: dict[str, str] = field(default_factory=dict)  # conversation id -> issue code (403, shape, echo)
    selected: int = 0
    budget_exhausted: bool = False
    requests: int = 0

    def _scans(self) -> list[ScanResult]:
        return [self.main, *([self.archived] if self.archived else []), *self.project_scans.values()]

    @property
    def echo_conversations(self) -> set[str]:
        """Conversations skipped because a listing item or the detail contained the credential."""
        out = {cid for s in self._scans() for cid in s.echo}
        return out | {cid for cid, code in self.detail_failed.items() if code == "credential_echo"}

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
        return max(0, self.selected - len(self.details) - len(self.detail_missing) - len(self.detail_failed))

    def deferral(self, at: str) -> Deferral:
        return Deferral(at, frozenset(self.details), frozenset(self.detail_missing | set(self.detail_failed)),
                        frozenset(self.project_scans), frozenset(self.project_unsupported | set(self.project_failed)))


def _last(ids: list[str], deferred: dict[str, str]) -> list[str]:
    """`ids` in order, with the deferred ones moved to the end, oldest failure first."""
    return [i for i in ids if i not in deferred] + sorted((i for i in ids if i in deferred),
                                                          key=lambda i: (deferred[i], i))


def select_details(listed: dict[str, Listed], stored: dict[str, _Stored],
                   deferred: dict[str, str] | None = None) -> list[str]:
    """Detail fetch order: new, previously missing, changed (newest first), then unversioned oldest-checked first;
    conversations whose detail failed in an earlier run (404, 403, odd shape, credential) come last, oldest first.

    A body is skipped only with comparable version evidence: the stored provider update time (full precision),
    else the stored `updated_at` (whole seconds, the importer's normalisation).
    """
    new, missing, changed, unversioned = [], [], [], []
    for cid, item in listed.items():
        s = stored.get(cid)
        key = -(item.update_epoch or 0.0)
        if s is None:
            new.append((key, cid))
        elif s.missing:
            missing.append((key, cid))
        elif item.update_epoch is None or (s.live_update is None and s.updated_epoch is None):
            unversioned.append((s.live_checked or "", cid))
        elif s.live_update is not None:
            if item.update_epoch > s.live_update:
                changed.append((key, cid))
        elif int(item.update_epoch) > int(s.updated_epoch or 0):
            changed.append((key, cid))
    queue = [c for _, c in sorted(new)] + [c for _, c in sorted(missing)] + [c for _, c in sorted(changed)] + \
        [c for _, c in sorted(unversioned)]
    return _last(queue, deferred or {})


def _object_failure(e: LiveSyncError, operation: str) -> bool:
    """A failure of one conversation or one project listing (skip it), not of the run."""
    return e.operation == operation and e.code in OBJECT_FAILURE_CODES


async def crawl(reader: ChatGPTReader, stored: dict[str, _Stored], settings: Settings,
                deferred: dict[str, Any] | None = None) -> Crawl:
    """All reads of one run. Hard failures (`LiveSyncError` with a stop code) propagate: nothing is imported.

    A 403, an unexpected shape or a credential echo on one detail or one project listing skips that object
    (like a detail 404); `deferred` (the state's failed ids) moves earlier failures to the end of the queue.
    """
    cfg = settings.live_sync
    deferred = deferred or {}
    deferred_convs = deferred.get("conversations") if isinstance(deferred.get("conversations"), dict) else {}
    deferred_projects = deferred.get("projects") if isinstance(deferred.get("projects"), dict) else {}
    out = Crawl()
    reserve = max(1, cfg.max_requests_per_run // DETAIL_RESERVE_SHARE)
    reader.cap = max(1, cfg.max_requests_per_run - reserve)
    try:
        out.main = await reader.scan_offset()
    except NotFoundError:
        raise LiveSyncError("upstream_changed", operation="list_conversations", http_status=404) from None
    out.budget_exhausted |= out.main.reason == "budget_exhausted"

    if cfg.include_archived and not out.budget_exhausted:
        try:
            out.archived = await reader.scan_offset(archived=True)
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
            out.projects, out.sidebar = await reader.scan_sidebar()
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
            scan = await reader.scan_project(pid)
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
    queue = select_details(out.listed(), stored, deferred_convs)
    out.selected = len(queue)
    streak = 0
    for cid in queue:
        if reader.detail_bytes > cfg.max_staged_bytes:
            out.budget_exhausted = True
            break
        try:
            out.details[cid] = await reader.conversation(cid)
        except BudgetExhausted:
            out.budget_exhausted = True
            break
        except NotFoundError:
            out.detail_missing.add(cid)  # listed, then gone: an incompleteness warning, never deletion evidence
        except LiveSyncError as e:
            if not _object_failure(e, "get_conversation"):
                raise
            out.detail_failed[cid] = e.code
            if cid not in deferred_convs and e.code != "credential_echo":
                streak += 1
                if streak >= OBJECT_FAILURE_LIMIT:
                    raise
        else:
            streak = 0
    out.requests = reader.requests
    return out


# --------------------------------------------------------------------------- crawl -> importer batch


@dataclass
class _Resolved:
    batch: ProviderBatch
    fresh_ids: set[str]
    provider_names: dict[str, str]
    discrepancies: int
    ambiguous: int
    anomalies: list[str]
    complete: bool
    echo: int  # conversations and projects skipped because they contained the credential


def _merge_archived(values: list[bool | None]) -> bool | None:
    stated = {v for v in values if v is not None}
    return stated.pop() if len(stated) == 1 else None


def resolve(crawl_result: Crawl, run_id: str, now: str, stored: dict[str, _Stored] | None = None,
            observed_at: str | None = None) -> _Resolved:
    """Turn what the run observed into fresh facts, keeping conflicts out of plan verification.

    A listing item's positive project id is evidence. Its null project is not (listings may send every key as
    null): it says "in no project" only when this run scanned the chat's last remotely known project to a
    proven end without it, or when project coverage is verified. A detail fetched in this run is evidence
    either way.
    """
    cr = crawl_result
    stored = stored or {}
    listed = cr.listed()
    in_projects: dict[str, set[str]] = {}
    for pid, scan in cr.project_scans.items():
        for cid in scan.items:
            in_projects.setdefault(cid, set()).add(pid)
    exhaustive = (VERIFIED_PROJECT_COVERAGE and cr.sidebar is not None and cr.sidebar.clean
                  and not cr.project_unsupported and not cr.project_failed
                  and all(s.clean for s in cr.project_scans.values()))

    def left_its_project(cid: str) -> bool:
        prev = stored.get(cid)
        if prev is None or not prev.remote_membership or prev.project_id is None:
            return False
        scan = cr.project_scans.get(prev.project_id)
        return scan is not None and scan.clean and cid not in scan.items

    membership: dict[str, str | None] = {}
    unverifiable: set[str] = set()
    discrepancies = ambiguous = 0
    for cid in set(listed) | set(cr.details):
        explicit: tuple[bool, str | None] = (False, None)
        if cid in cr.details:
            pid, known, _ = project_membership(cr.details[cid])
            explicit = (known, pid)
        if not explicit[0] and cid in listed and listed[cid].membership_known:
            item = listed[cid]
            if item.project_id is not None:
                explicit = (True, item.project_id)
            elif exhaustive or left_its_project(cid):
                explicit = (True, None)
        positive = in_projects.get(cid, set())
        if len(positive) > 1:
            ambiguous += 1
            unverifiable.add(cid)  # conflicting project listings: keep previous facts, claim nothing
            continue
        if positive:
            pid = next(iter(positive))
            membership[cid] = pid
            if explicit[0] and explicit[1] != pid:
                discrepancies += 1
                unverifiable.add(cid)
            continue
        if explicit[0]:
            membership[cid] = explicit[1]
            scan = cr.project_scans.get(explicit[1]) if explicit[1] else None
            if scan is not None and scan.clean:
                discrepancies += 1  # the project's own complete listing does not contain it
                unverifiable.add(cid)
            continue
        if exhaustive:
            membership[cid] = None

    archived: dict[str, bool] = {}
    scans = [cr.main, *([cr.archived] if cr.archived else []), *cr.project_scans.values()]
    for cid in listed:
        v = _merge_archived([s.items[cid].is_archived for s in scans if cid in s.items])
        if v is not None:
            archived[cid] = v

    live_meta: dict[str, dict[str, Any]] = {}
    for cid, obj in cr.details.items():
        raw = obj.get("update_time")
        detail_epoch = precise_epoch(raw) if raw is not None else None
        live_meta[cid] = {"update_time": detail_epoch, "checked_at": now}

    projects: dict[str, ProviderProject] = {
        p.id: ProviderProject(p.id, p.name, p.instructions) for p in cr.projects.values()}
    for pid in cr.project_scans:
        projects.setdefault(pid, ProviderProject(pid))
    names = {p.id: n for p in cr.projects.values() if (n := _clean_project_name(p.name))}

    anomalies: list[str] = []
    if not cr.main.clean:
        anomalies.append(f"main conversation list did not reach a proven end ({cr.main.reason})")
    if cr.archive_verdict in ("filter_ignored", "unknown_shape", "unsupported", "partial"):
        anomalies.append(f"archived conversation list: {cr.archive_verdict.replace('_', ' ')}")
    if cr.sidebar_unsupported:
        anomalies.append("project sidebar is not supported: project names and empty projects are unavailable")
    elif cr.sidebar is not None and not cr.sidebar.clean:
        anomalies.append(f"project sidebar did not reach a proven end ({cr.sidebar.reason})")
    if cr.project_unsupported:
        anomalies.append(f"{len(cr.project_unsupported)} project conversation list(s) not supported")
    failed_projects = sum(1 for code in cr.project_failed.values() if code != "credential_echo")
    if failed_projects:
        anomalies.append(f"{failed_projects} project conversation list(s) could not be read (403 or an unexpected "
                         "shape); kept as they were, scanned last next time")
    unclean = sum(1 for s in cr.project_scans.values() if not s.clean)
    if unclean:
        anomalies.append(f"{unclean} project conversation list(s) did not reach a proven end")
    if cr.detail_missing:
        anomalies.append(f"{len(cr.detail_missing)} listed conversation(s) could not be read (404); kept as they were")
    failed_details = sum(1 for code in cr.detail_failed.values() if code != "credential_echo")
    if failed_details:
        anomalies.append(f"{failed_details} listed conversation(s) could not be read (403 or an unexpected shape); "
                         "kept as they were, retried last next time")
    echo = len(cr.echo_conversations) + len(cr.echo_projects)
    if echo:
        anomalies.append(f"{len(cr.echo_conversations)} conversation(s) and {len(cr.echo_projects)} project(s) "
                         "contain the configured ChatGPT credential and were skipped, not stored: remove it from "
                         "the chat or project, or rotate the credential")
    if discrepancies:
        anomalies.append(f"{discrepancies} conversation(s) with conflicting project evidence; listing preferred, "
                         "excluded from plan verification")
    if ambiguous:
        anomalies.append(f"{ambiguous} conversation(s) listed in more than one project; previous membership kept")
    complete = (VERIFIED_INVENTORY_COVERAGE and not anomalies and not cr.budget_exhausted
                and cr.archive_verdict == "plausible" and cr.sidebar is not None and cr.sidebar.clean)
    warnings = list(anomalies)
    listing_scans = [cr.main, cr.archived, cr.sidebar, *cr.project_scans.values()]
    if any(s is not None and s.reason == "budget_exhausted" for s in listing_scans):
        warnings.append("listing pages alone used up their share of the request budget: raise "
                        "ORGANIZER_LIVE_SYNC_MAX_REQUESTS_PER_RUN or import an export; this run is not a full sync")
    if cr.budget_exhausted:
        warnings.append(f"request budget used up: {cr.pending_details} selected conversation(s) not fetched yet")
    batch = ProviderBatch(run_id=run_id, details=list(cr.details.values()), seen=set(listed) | set(cr.details),
                          membership=membership, unverifiable=unverifiable, archived=archived, live_meta=live_meta,
                          projects=list(projects.values()), complete=complete, warnings=warnings,
                          observed_at=observed_at)
    fresh = {cid for cid in membership if cid not in unverifiable}
    return _Resolved(batch, fresh, names, discrepancies, ambiguous, anomalies, complete, echo)


def _checkpoint(cr: Crawl) -> dict[str, Any]:
    newest = max((i.update_epoch for i in cr.listed().values() if i.update_epoch is not None), default=None)
    return {"main_pages": cr.main.pages, "main_last_offset": cr.main.last_offset,
            "high_water": _iso(newest) if newest is not None else None, "archive": cr.archive_verdict,
            "projects_scanned": len(cr.project_scans), "pending_details": cr.pending_details}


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
    return LiveSyncCrashed(f"{what} failed unexpectedly ({type(e).__name__}); nothing was imported")


def run_live_sync(db: Database, settings: Settings, *, actor: str, unattended: bool = False,
                  progress: Progress = None, transport: httpx.AsyncBaseTransport | None = None, env: Any = None,
                  clock: Callable[[], float] | None = None, sleep: Any = None,
                  wall: Callable[[], float] | None = None) -> dict[str, Any]:
    """One live sync run. Returns `{"summary": RunSummary | None, "skipped": reason | None, "import",
    "verification", "landed": bool}`. Never raises for upstream problems: they become the summary's `issue`."""
    import time

    wall = wall or time.time
    cfg = settings.live_sync
    out: dict[str, Any] = {"summary": None, "skipped": None, "import": None, "verification": None, "landed": False}

    def report(f: float, msg: str) -> None:
        if progress is not None:
            progress(max(0.0, min(1.0, f)), msg)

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
            baseline = db.scalar("SELECT id FROM snapshots ORDER BY created_at DESC, rowid DESC LIMIT 1")
            stored = _stored_index(db)
            deferred = load_state(db).get("deferred")
            run_id = new_id("live")
            report(0.02, "live sync: reading ChatGPT")

            async def fetch() -> Crawl:
                kw: dict[str, Any] = {"transport": transport, "wall": wall}
                if clock is not None:
                    kw["clock"] = clock
                if sleep is not None:
                    kw["sleep"] = sleep
                reader = ChatGPTReader(creds, cfg.auth_mode, cfg, **kw)
                try:
                    return await crawl(reader, stored, settings, deferred if isinstance(deferred, dict) else None)
                finally:
                    counter.requests = reader.requests
                    await reader.aclose()

            try:
                cr: Crawl = _run_async(fetch())
                resolved = resolve(cr, run_id, utcnow(), stored, observed_at=started)
            except LiveSyncError as e:
                log.warning("live sync stopped", extra={"code": e.code, "operation": e.operation,
                                                        "http_status": e.http_status})
                out["summary"] = summary(started, "failed", requests=counter.requests, issue=e.issue())
                record_run(db, out["summary"], actor=actor, retry_at=e.retry_at,
                           pause_code=e.code if e.code in PAUSE_CODES else None)
                return out
            except Exception as e:
                raise _contained("live sync", e) from None

            deferral = cr.deferral(utcnow())
            counts = {"requests": cr.requests, "conversations_seen": len(resolved.batch.seen),
                      "details_fetched": len(cr.details), "projects_seen": len(resolved.batch.projects)}
            report(0.6, "live sync: importing")
            try:
                result = import_conversations(db, resolved.batch, actor=actor, expected_snapshot_id=baseline)
            except ImportBusy:
                out["summary"] = summary(started, "busy", **counts, issue=_issue("busy"))
                record_run(db, out["summary"], actor=actor, deferral=deferral)
                return out
            except Exception as e:  # noqa: BLE001 - reported as import_failed; the error type is logged only
                log.error("live sync import failed", extra={"error_type": type(e).__name__})
                out["summary"] = summary(started, "failed", **counts, issue=_issue("import_failed"))
                record_run(db, out["summary"], actor=actor, deferral=deferral)
                return out
    except LiveSyncBusy:
        out["summary"] = summary(started, "busy", issue=_issue("busy"))
        record_run(db, out["summary"], actor=actor)
        return out

    out["import"], out["landed"] = result, True
    report(0.7, "live sync: verifying plan items")
    try:
        from ..execution.executor import verify_against_snapshot

        out["verification"] = verify_against_snapshot(
            db, result["snapshot_id"], actor=actor, conversation_ids=resolved.fresh_ids,
            provider_names=resolved.provider_names, observed_at=started)
    except Exception as e:  # noqa: BLE001 - verification problems must not lose the import
        out["verification"] = {"error": type(e).__name__}
    if resolved.provider_names:
        from ..services import _retire_stale_names

        _retire_stale_names(db, list(resolved.provider_names))
    issue = None
    if resolved.echo:
        issue = _issue("credential_echo")  # the owner has to act: say it before budget or coverage
    elif cr.budget_exhausted:
        issue = _issue("budget_exhausted")
    elif resolved.anomalies:
        issue = _issue("coverage_unverified")
    out["summary"] = summary(started, "partial" if issue else "succeeded", **counts,
                             inventory_complete=resolved.complete, import_id=result["import_id"],
                             snapshot_id=result["snapshot_id"], issue=issue)
    record_run(db, out["summary"], actor=actor, checkpoint=_checkpoint(cr), deferral=deferral)
    report(0.75, "live sync: imported")
    return out


def mark_pipeline_failed(db: Database, run: dict[str, Any], *, actor: str) -> dict[str, Any]:
    """The import landed but the pipeline after it failed: say so in the run summary."""
    run = {**run, "status": "partial", "finished_at": utcnow(), "issue": _issue("pipeline_failed")}
    record_run(db, run, actor=actor)
    return run


def run_live_ingest(db: Database, settings: Settings, *, actor: str, progress: Progress = None,
                    **kw: Any) -> dict[str, Any]:
    """`Sync now`: the live step and, when it imported something, the incremental pipeline (no inbox scan)."""
    from ..pipeline import run_pipeline

    res = run_live_sync(db, settings, actor=actor, unattended=False,
                        progress=(lambda f, m: progress(0.4 * f, m)) if progress else None, **kw)
    out: dict[str, Any] = {"live_sync": res["summary"], "import": res["import"], "verification": res["verification"],
                           "pipeline": None}
    if res["landed"]:
        try:
            out["pipeline"] = run_pipeline(db, settings, only_changed=True, actor=actor,
                                           progress=(lambda f, m: progress(0.4 + 0.6 * f, m)) if progress else None)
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
    except LiveSyncBusy as e:
        raise Conflict(str(e)) from None
    report = {"checked_at": utcnow(), "auth_mode": mode, "rows": rows, "requests": counter.requests}
    with db.tx() as c:
        c.execute(
            "INSERT INTO sync_state (id, last_sync_at, cursor, status, details) VALUES (?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET last_sync_at = excluded.last_sync_at, status = excluded.status, "
            "details = excluded.details",
            (PROBE_STATE_PREFIX + mode, report["checked_at"], None,
             "ok" if all(r["ok"] is not False for r in rows) else "failed", dumps(report)),
        )
    if rate_retry is not None:
        _update_state(db, lambda state: state.update(retry_at=_iso(rate_retry)))
    db.audit(actor, "live_sync.probe", "sync", PROBE_STATE_PREFIX + mode,
             {"rows": [{k: r[k] for k in ("operation", "ok", "http_status", "reason")} for r in rows],
              "requests": counter.requests})
    return report
