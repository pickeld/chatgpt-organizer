"""Live catch-up: whether, and when, one extra automatic live run may start. Persisted state only.

A live attempt that stopped with work left over may be followed by one catch-up run, off the hourly grid
(`scheduler/jobs.py` arms it as a one-shot job). It chains on `rate_limited` (also when the listings failed before
an import), `budget_exhausted`, or a positive `pending_details` in the checkpoint that attempt just landed. Any
attempt that landed a checkpoint chains only when that backlog fell below the previous checkpoint's; never on `inventory_complete=false` or
`coverage_unverified` alone. It is vetoed by a busy attempt, missing credentials, a credential echo, a pause code,
a local import or pipeline failure, the daily cap, or the low-progress backoff.

Single use: each attempt gets at most one catch-up job. The job stores the attempt as `dispatched` before it runs
`run_sync`, so a job that crashes, loses to a busy contender or a busy import lock, or is skipped, never re-arms
for the same attempt; only a new live summary can chain again. A job that raises also suppresses the latest attempt.
One exception: a job that finds another process's live run still in progress (a CLI run draining its previews after
its summary was stored) is pushed back by 10 minutes (at least the min-gap) instead, at most 3 times
(`defer_busy`), then it is used up.

Everything here reads `sync_state` and the `jobs` table: it never contacts ChatGPT and never arms a job (status
reads use it too). `run_live_sync`'s cooldown check under the outbound lock stays the final guard.

Timing: `max(retry_at, now, last_finished + min_gap) + backoff + jitter`, armed only when that is earlier than the
first interval tick that may start a live attempt (one after the cooldown and the min-gap). The min-gap runs from
the last attempt that sent a request: a refusal that sent nothing does not start it. After an `upstream_error` or
`transport_error` stop the floor is at least 15 minutes after that attempt finished. The 30-120 s jitter is
derived from the attempt, so reconciling the same attempt again (a restart) gives the same time.

Backoff: the `sync_state` row `chatgpt_catch_up` keeps the last processed attempt (the live summary's
`started_at`; a refusal that sent nothing keeps the attempt before it), the low-progress streak, the backlog at that attempt and the one before, the finish of the last
attempt that sent a request, the attempt whose job failed locally (`suppressed`), and the attempt whose catch-up
job ran (`dispatched`). The live sync's own `chatgpt_live` row is never written here. One low-progress attempt
still gets the normal retry; consecutive ones wait 15, then 30 more minutes; after that only the hourly schedule
runs until an attempt makes healthy progress (or lands with nothing to catch up on). An upstream or transport error
stop always counts as low progress; a failed attempt never resets the streak.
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
from ..integrations.chatgpt_reader import DEFAULT_COOLDOWN_SECONDS, PAUSE_CODES
from ..storage.db import Database, dumps, loads, utcnow

log = logging.getLogger(__name__)

STATE_ID = "chatgpt_catch_up"
JITTER_MIN_SECONDS, JITTER_MAX_SECONDS = 30, 120
BACKOFF_SECONDS = (0.0, 15 * 60.0, 30 * 60.0)  # low-progress streak 1, 2, 3; a longer streak: hourly only
DAY_SECONDS = 24 * 3600
SYNC_JOB_KINDS = ("sync", "chatgpt_sync")
BUSY_DEFER_SECONDS = 10 * 60.0  # a catch-up that met another process's live run waits this long (or the min-gap)
MAX_BUSY_DEFERRALS = 3  # then it is used up: a preview drain is bounded well inside 3 deferrals
TRIGGER_CODES = ("rate_limited", "budget_exhausted")
ERROR_STOP_CODES = frozenset({"upstream_error", "transport_error"})  # never healthy; 15 min floor before chaining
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


def _landed(state: dict[str, Any], last: dict[str, Any]) -> bool:
    """`last` landed an import, so the checkpoint is its own (not an older attempt's)."""
    success = state.get("last_success")
    return bool(last.get("import_id")) and isinstance(success, dict) and success.get("import_id") == last["import_id"]


def _landed_pending(state: dict[str, Any], last: dict[str, Any]) -> int:
    """`pending_details` of the checkpoint `last` itself landed (0 when it landed nothing: the checkpoint is older)."""
    return (backlog(state) or 0) if _landed(state, last) else 0


def _identity(last: dict[str, Any], row: dict[str, Any]) -> str:
    """The attempt a catch-up belongs to. A refusal that sent nothing (a cooldown or credential refusal by the CLI or
    a queued Sync now) is no new attempt: it keeps the last attempt that sent a request, so it can neither re-arm a
    used or suppressed catch-up nor get one of its own."""
    if not (_count(last.get("requests")) or 0) and isinstance(row.get("attempt"), str):
        return row["attempt"]
    return last["started_at"]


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


def _backlog_fell(state: dict[str, Any], last: dict[str, Any], row: dict[str, Any]) -> bool:
    """The backlog `last` landed is smaller than the checkpoint's before it (or there is nothing to compare)."""
    before = _count(row.get("backlog_before") if row.get("attempt") == last["started_at"] else row.get("backlog"))
    return before is None or _landed_pending(state, last) < before


def started_jobs(db: Database, now: float, *, exclude_job: str | None = None) -> int:
    """Sync jobs (hourly, manual and catch-up) started in the last 24 hours, except `exclude_job` (the job asking)."""
    marks = ",".join("?" * len(SYNC_JOB_KINDS))
    sql = f"SELECT COUNT(*) FROM jobs WHERE kind IN ({marks}) AND started_at >= ?"  # noqa: S608
    params: tuple[Any, ...] = (*SYNC_JOB_KINDS, _iso(now - DAY_SECONDS))
    if exclude_job is not None:
        sql, params = sql + " AND id != ?", (*params, exclude_job)
    return int(db.scalar(sql, params) or 0)


def last_sent_finished(state: dict[str, Any], row: dict[str, Any]) -> float | None:
    """When the last live attempt that sent a request finished. A refusal that sent nothing never counts."""
    times = [_parse_iso(row.get("sent_finished_at"))]
    last = _last_run(state)
    if last is not None and (_count(last.get("requests")) or 0) > 0:
        times.append(_parse_iso(last.get("finished_at")))
    return max((t for t in times if t is not None), default=None)


def automatic_floor(state: dict[str, Any], settings: Settings, row: dict[str, Any]) -> float:
    """Before this time no automatic live attempt starts: the cooldown, and the min-gap after the last attempt."""
    floor = _parse_iso(state.get("retry_at")) or 0.0
    cfg = settings.organizer.sync
    if cfg.catch_up_enabled and (finished := last_sent_finished(state, row)) is not None:
        floor = max(floor, finished + cfg.catch_up_min_gap_minutes * 60)
    return floor


def _next_streak(state: dict[str, Any], last: dict[str, Any], streak: int, min_progress: int) -> int:
    if _issue_code(last) in ERROR_STOP_CODES:
        return streak + 1
    if last.get("status") == "failed":  # never resets the streak, whatever it fetched
        return streak + 1 if trigger(state, last) is not None else streak
    if (_count(last.get("details_fetched")) or 0) >= min_progress:
        return 0
    if trigger(state, last) is not None:
        return streak + 1
    if veto(last) is None and last.get("status") != "failed":
        return 0  # landed with nothing left to catch up on
    return streak


def _save_row(c: Any, row: dict[str, Any]) -> None:
    c.execute(
        "INSERT INTO sync_state (id, last_sync_at, cursor, status, details) VALUES (?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET last_sync_at = excluded.last_sync_at, status = excluded.status, "
        "details = excluded.details",
        (STATE_ID, utcnow(), None, None, dumps(row)))


def _read_row(c: Any) -> dict[str, Any]:
    r = c.execute("SELECT details FROM sync_state WHERE id = ?", (STATE_ID,)).fetchone()
    row = loads(r["details"], {}) if r is not None else {}
    return row if isinstance(row, dict) else {}


def note_attempt(db: Database, settings: Settings, *, failed: bool = False) -> dict[str, Any]:
    """Count the latest live attempt into the low-progress streak once; returns the row.

    Not counted: one that sent no request (a cooldown or credential refusal) or lost to another run (`busy`), or
    one already counted (a restart, another reconcile). `failed`: the job that just ran failed locally (an
    exception, or a pipeline error behind a kept import), so the latest attempt never chains, whichever job made it.
    """
    min_progress = settings.organizer.sync.catch_up_min_progress
    with db.tx() as c:
        row = _read_row(c)
        state = load_state(db)
        last = _last_run(state)
        changed = False
        if last is not None and last["started_at"] != row.get("attempt") and (_count(last.get("requests")) or 0) > 0:
            row.update(attempt=last["started_at"], counted_at=utcnow())
            if isinstance(last.get("finished_at"), str):
                row["sent_finished_at"] = last["finished_at"]
            if last.get("status") != "busy":
                row.update(streak=_next_streak(state, last, _count(row.get("streak")) or 0, min_progress),
                           backlog_before=row.get("backlog"), backlog=backlog(state))
            changed = True
        if failed and last is not None and row.get("suppressed") != (ident := _identity(last, row)):
            row["suppressed"] = ident
            changed = True
        if changed:
            _save_row(c, row)
    return row


def defer_busy(db: Database, settings: Settings, attempt: str, *, now: float) -> bool:
    """The catch-up for `attempt` fired while another process's live run (a CLI run draining its previews) still
    holds the outbound lock. Push it back by `BUSY_DEFER_SECONDS` (at least the min-gap) without using it up, at
    most `MAX_BUSY_DEFERRALS` times; returns False once that is spent (the caller then marks it dispatched)."""
    gap = max(BUSY_DEFER_SECONDS, settings.organizer.sync.catch_up_min_gap_minutes * 60)
    with db.tx() as c:
        row = _read_row(c)
        used = (_count(row.get("busy_deferrals")) or 0) if row.get("busy_attempt") == attempt else 0
        if used >= MAX_BUSY_DEFERRALS:
            return False
        row.update(busy_attempt=attempt, busy_deferrals=used + 1, busy_until=_iso(now + gap))
        _save_row(c, row)
    return True


def mark_dispatched(db: Database, attempt: str) -> None:
    """A catch-up job for `attempt` is about to run: no other catch-up job is ever armed for that attempt."""
    with db.tx() as c:
        row = _read_row(c)
        row["dispatched"] = attempt
        _save_row(c, row)


def plan(db: Database, settings: Settings, *, now: float, configured: bool, scheduler_active: bool,
         first_tick: FirstTick, jitter: Callable[[str], float] = default_jitter,
         exclude_job: str | None = None) -> Decision:
    """Whether a catch-up is permitted now, and its timing. A local read: never arms or sends anything.
    `exclude_job`: the running catch-up job asking, which does not count toward the daily cap."""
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
    ident = _identity(last, row)
    if row.get("dispatched") == ident:
        return Decision(None, "already_dispatched")
    if row.get("suppressed") == ident:
        return Decision(None, "local_failure")
    # Any attempt that landed a checkpoint chains only while its backlog shrinks (a 429 or a used-up budget too: a
    # backlog the run cannot reduce would otherwise chain to the daily cap). A 429 before anything landed keeps its
    # single retry.
    if (cause == "pending_details" or _landed(state, last)) and not _backlog_fell(state, last, row):
        return Decision(None, "backlog_not_shrinking")
    if started_jobs(db, now, exclude_job=exclude_job) >= cfg.catch_up_max_runs_per_day:
        return Decision(None, "daily_cap")
    streak = _count(row.get("streak")) or 0  # of the latest attempt that sent a request
    if streak > len(BACKOFF_SECONDS):
        return Decision(None, "low_progress")
    backoff = BACKOFF_SECONDS[max(streak, 1) - 1]
    tick_floor = floor = automatic_floor(state, settings, row)
    finished = _parse_iso(last.get("finished_at"))
    if _issue_code(last) in ERROR_STOP_CODES and finished is not None:
        floor = max(floor, finished + DEFAULT_COOLDOWN_SECONDS)
    if row.get("busy_attempt") == ident and (busy_until := _parse_iso(row.get("busy_until"))) is not None:
        floor = max(floor, busy_until)  # it fired while another process's live run was still in progress
    gate = floor + backoff
    at = max(floor, now) + backoff + jitter(ident)
    cu = CatchUp(attempt=ident, trigger=cause, gate=gate, at=at, tick=first_tick(tick_floor))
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
    floor = max(automatic_floor(state, settings, load_row(db)), now)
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
