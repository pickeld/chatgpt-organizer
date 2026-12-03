"""Live catch-up: whether, and when, one extra automatic live run may start. Persisted state only.

A live attempt that stopped with work left over may be followed by one catch-up run, off the hourly grid
(`scheduler/jobs.py` arms it as a one-shot job). It chains on `rate_limited` (also when the listings failed before
an import), `budget_exhausted`, or a positive `pending_details` in the checkpoint that attempt just landed; never
on `inventory_complete=false` or `coverage_unverified` alone. It is vetoed by a busy attempt, missing
credentials, a credential echo, a pause code, a local import or pipeline failure, the daily cap, or the
low-progress backoff.

Everything here reads `sync_state` and the `jobs` table: it never contacts ChatGPT and never arms a job (status
reads use it too). `run_live_sync`'s cooldown check under the outbound lock stays the final guard.

Timing: `max(retry_at, now, last_finished + min_gap) + backoff + jitter`, armed only when that is earlier than the
first interval tick that may start a live attempt (one after the cooldown and the min-gap). The 30-120 s jitter is
derived from the attempt, so reconciling the same attempt again (a restart) gives the same time.

Backoff: the `sync_state` row `chatgpt_catch_up` keeps the last processed attempt (the live summary's
`started_at`), the low-progress streak, and the attempt whose job failed locally (`suppressed`). The live sync's own
`chatgpt_live` row is never written here. One low-progress attempt still gets the normal retry; consecutive ones
wait 15, then 30 more minutes; after that only the hourly schedule runs until an attempt makes healthy progress (or
leaves nothing to catch up on).
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from ..config import Settings
from ..discovery.chatgpt_sync import _iso, _parse_iso, load_state
from ..integrations.chatgpt_reader import PAUSE_CODES
from ..storage.db import Database, dumps, loads, utcnow

log = logging.getLogger(__name__)

STATE_ID = "chatgpt_catch_up"
JITTER_MIN_SECONDS, JITTER_MAX_SECONDS = 30, 120
BACKOFF_SECONDS = (0.0, 15 * 60.0, 30 * 60.0)  # low-progress streak 1, 2, 3; a longer streak: hourly only
DAY_SECONDS = 24 * 3600
SYNC_JOB_KINDS = ("sync", "chatgpt_sync")
TRIGGER_CODES = ("rate_limited", "budget_exhausted")
VETO_CODES = frozenset({"busy", "not_configured", "credential_echo", "import_failed", "pipeline_failed"}) | PAUSE_CODES

FirstTick = Callable[[float], float | None]  # the first interval tick at or after a time (epoch s), or None


@dataclass(frozen=True)
class CatchUp:
    attempt: str  # the live summary's started_at
    trigger: str  # rate_limited | budget_exhausted | pending_details
    gate: float  # earliest permitted start: max(retry_at, last_finished + min_gap) + backoff
    at: float  # when to dispatch: max(gate, now + backoff) + jitter
    tick: float | None  # the first eligible interval tick

    @property
    def armable(self) -> bool:
        return self.tick is None or self.at < self.tick


@dataclass(frozen=True)
class Decision:
    catch_up: CatchUp | None  # set while a catch-up is permitted (armed only when `armable`)
    why: str  # "catch_up", "interval_sooner", or why not (a veto, "no_trigger", "daily_cap", "low_progress"...)


def default_jitter(attempt: str) -> float:
    h = int.from_bytes(hashlib.sha256(attempt.encode()).digest()[:4], "big")
    return float(JITTER_MIN_SECONDS + h % (JITTER_MAX_SECONDS - JITTER_MIN_SECONDS + 1))


def load_row(db: Database) -> dict[str, Any]:
    row = db.one("SELECT details FROM sync_state WHERE id = ?", (STATE_ID,))
    out = loads(row["details"], {}) if row is not None else {}
    return out if isinstance(out, dict) else {}


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _last_run(state: dict[str, Any]) -> dict[str, Any] | None:
    last = state.get("last_run")
    return last if isinstance(last, dict) and isinstance(last.get("started_at"), str) else None


def _issue_code(last: dict[str, Any]) -> str | None:
    issue = last.get("issue")
    return issue.get("code") if isinstance(issue, dict) else None


def backlog(state: dict[str, Any]) -> int | None:
    """The latest published checkpoint's selected details not yet attempted; None when unknown."""
    cp = state.get("checkpoint")
    return _count(cp.get("pending_details")) if isinstance(cp, dict) else None


def _landed_pending(state: dict[str, Any], last: dict[str, Any]) -> int:
    """`pending_details` of the checkpoint `last` itself landed (0 when it landed nothing: the checkpoint is older)."""
    success = state.get("last_success")
    if not last.get("import_id") or not isinstance(success, dict) or success.get("import_id") != last["import_id"]:
        return 0
    return backlog(state) or 0


def trigger(state: dict[str, Any], last: dict[str, Any]) -> str | None:
    code = _issue_code(last)
    if code in TRIGGER_CODES:
        return code
    return "pending_details" if _landed_pending(state, last) > 0 else None


def veto(last: dict[str, Any]) -> str | None:
    if last.get("status") == "busy":
        return "busy"
    code = _issue_code(last)
    return code if code in VETO_CODES else None


def started_jobs(db: Database, now: float) -> int:
    """Sync jobs (hourly, manual and catch-up) started in the last 24 hours."""
    marks = ",".join("?" * len(SYNC_JOB_KINDS))
    return int(db.scalar(f"SELECT COUNT(*) FROM jobs WHERE kind IN ({marks}) AND started_at >= ?",  # noqa: S608
                         (*SYNC_JOB_KINDS, _iso(now - DAY_SECONDS))) or 0)


def automatic_floor(state: dict[str, Any], settings: Settings) -> float:
    """Before this time no automatic live attempt starts: the cooldown, and the min-gap after the last attempt."""
    floor = _parse_iso(state.get("retry_at")) or 0.0
    cfg = settings.organizer.sync
    last = _last_run(state)
    if cfg.catch_up_enabled and last is not None:
        finished = _parse_iso(last.get("finished_at"))
        if finished is not None:
            floor = max(floor, finished + cfg.catch_up_min_gap_minutes * 60)
    return floor


def note_attempt(db: Database, settings: Settings, *, failed_since: str | None = None) -> dict[str, Any]:
    """Count the latest live attempt into the low-progress streak once; returns the row.

    Not an attempt: one that sent no request (a cooldown or credential refusal) or lost to another run (`busy`), or
    one already counted (a restart, another reconcile). `failed_since`: the job that just ran started then and failed
    locally, so its live attempt (if it made one) never chains.
    """
    min_progress = settings.organizer.sync.catch_up_min_progress
    with db.tx() as c:
        r = c.execute("SELECT details FROM sync_state WHERE id = ?", (STATE_ID,)).fetchone()
        row = loads(r["details"], {}) if r is not None else {}
        row = row if isinstance(row, dict) else {}
        state = load_state(db)
        last = _last_run(state)
        changed = False
        if last is not None and last["started_at"] != row.get("attempt") and (_count(last.get("requests")) or 0) > 0 \
                and last.get("status") != "busy":
            streak = _count(row.get("streak")) or 0
            if (_count(last.get("details_fetched")) or 0) >= min_progress:
                streak = 0
            elif trigger(state, last) is not None:
                streak += 1
            elif veto(last) is None:
                streak = 0  # nothing left to catch up on
            row.update(attempt=last["started_at"], streak=streak, counted_at=utcnow())
            changed = True
        if failed_since is not None and last is not None and last["started_at"] >= failed_since \
                and row.get("suppressed") != last["started_at"]:
            row["suppressed"] = last["started_at"]
            changed = True
        if changed:
            c.execute(
                "INSERT INTO sync_state (id, last_sync_at, cursor, status, details) VALUES (?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET last_sync_at = excluded.last_sync_at, status = excluded.status, "
                "details = excluded.details",
                (STATE_ID, utcnow(), None, None, dumps(row)))
    return row


def plan(db: Database, settings: Settings, *, now: float, configured: bool, scheduler_active: bool,
         first_tick: FirstTick, jitter: Callable[[str], float] = default_jitter) -> Decision:
    """Whether a catch-up is permitted now, and its timing. A local read: never arms or sends anything."""
    cfg = settings.organizer.sync
    if not settings.live_sync.enabled:
        return Decision(None, "disabled")
    if not configured:
        return Decision(None, "not_configured")
    if not scheduler_active:
        return Decision(None, "no_scheduler")
    if not cfg.catch_up_enabled:
        return Decision(None, "catch_up_disabled")
    state = load_state(db)
    if state.get("paused"):
        return Decision(None, "paused")
    last = _last_run(state)
    if last is None:
        return Decision(None, "no_run")
    if (why := veto(last)) is not None:
        return Decision(None, why)
    if (cause := trigger(state, last)) is None:
        return Decision(None, "no_trigger")
    row = load_row(db)
    if row.get("suppressed") == last["started_at"]:
        return Decision(None, "local_failure")
    if started_jobs(db, now) >= cfg.catch_up_max_runs_per_day:
        return Decision(None, "daily_cap")
    streak = _count(row.get("streak")) or 0  # of the latest attempt that sent a request
    if streak > len(BACKOFF_SECONDS):
        return Decision(None, "low_progress")
    backoff = BACKOFF_SECONDS[max(streak, 1) - 1]
    floor = automatic_floor(state, settings)
    gate = floor + backoff
    at = max(floor, now) + backoff + jitter(last["started_at"])
    cu = CatchUp(attempt=last["started_at"], trigger=cause, gate=gate, at=at, tick=first_tick(floor))
    return Decision(cu, "catch_up" if cu.armable else "interval_sooner")


class Schedule(Protocol):
    @property
    def active(self) -> bool: ...

    def first_tick(self, ts: float) -> float | None: ...

    def catch_up_at(self) -> float | None: ...


def live_schedule(db: Database, settings: Settings, live: dict[str, Any], sched: Schedule | None, *,
                  now: float) -> dict[str, Any]:
    """`next_run` and `backlog` of `LiveSyncStatus`: the next eligible automatic live attempt, from armed jobs."""
    state = load_state(db)
    out: dict[str, Any] = {"next_run": None, "backlog": backlog(state)}
    if sched is None or not sched.active or not live.get("enabled") or not live.get("configured") \
            or live.get("paused"):
        return out
    floor = max(automatic_floor(state, settings), now)
    options: list[tuple[float, str]] = []
    if (at := sched.catch_up_at()) is not None and at >= floor:
        options.append((at, "catch_up"))
    if (tick := sched.first_tick(floor)) is not None:
        options.append((tick, "interval"))
    if options:
        at, reason = min(options)
        out["next_run"] = {"at": _iso(at), "reason": reason}
    return out


def with_schedule(live: dict[str, Any], db: Database, settings: Settings, sched: Schedule | None, *,
                  now: float | None = None) -> dict[str, Any]:
    """A `LiveSyncStatus` dict plus `next_run` and `backlog`. Status must always answer: a failure gives nulls."""
    try:
        extra = live_schedule(db, settings, live, sched, now=time.time() if now is None else now)
    except Exception as e:  # noqa: BLE001
        log.warning("live sync schedule projection failed", extra={"error_type": type(e).__name__})
        extra = {"next_run": None, "backlog": None}
    return {**live, **extra}
