"""Helpers shared by the planner, executor, rollback and manifest (not a public contract)."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from ..storage.db import Database, loads

# Plan item statuses (plan_items.status).
PENDING = "pending"
MARKED_APPLIED = "marked_applied"
VERIFIED = "verified"
SKIPPED = "skipped"
FAILED = "failed"
STALE = "stale"
SUPERSEDED = "superseded"
UNKNOWN = "unknown"  # automated write with an uncertain outcome; reconciled on the next apply

# Plan statuses (plans.status).
PLAN_READY = "ready"
PLAN_APPLYING = "applying"
PLAN_APPLIED = "applied"
PLAN_PARTIAL = "partially_applied"
PLAN_SUPERSEDED = "superseded"

# Operation statuses whose outcome is not settled yet (journaled intent, write in progress or uncertain).
OP_IN_FLIGHT = ("intent", "applying", "verifying", "unknown")

# An automated apply holds its plan in 'applying' under a lease that it renews after every item. A claim older than
# this belongs to a process that died (crash, OOM, container stop) and may be taken over: the next apply reconciles
# every in-flight operation by its idempotency key before any retry, so taking over never duplicates a write.
APPLY_LEASE_SECONDS = 15 * 60

_JSON_ITEM_COLS = ("evidence",)
_JSON_OP_COLS = ("previous_state", "new_state")


def idempotency_key(kind: str, entity_id: str, from_value: str | None, to_value: str | None,
                    version: str | int | None) -> str:
    """sha256(kind|entity|from|to|content_hash-or-profile-version). Stable across plans."""
    raw = "|".join([kind, entity_id, from_value or "", to_value or "", "" if version is None else str(version)])
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def row_dict(row: sqlite3.Row | None, json_cols: tuple[str, ...] = ()) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    for c in json_cols:
        if c in d:
            d[c] = loads(d[c], None)
    return d


def item_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return row_dict(row, _JSON_ITEM_COLS)


def op_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return row_dict(row, _JSON_OP_COLS)


def get_item(db: Database, item_id: str) -> dict[str, Any] | None:
    return item_dict(db.one("SELECT * FROM plan_items WHERE id = ?", (item_id,)))


def get_operation(db: Database, operation_id: str) -> dict[str, Any] | None:
    return op_dict(db.one("SELECT * FROM operations WHERE id = ?", (operation_id,)))


def project_names(db: Database) -> dict[str, tuple[str, bool]]:
    """project id -> (display name, name_known)."""
    return {r["id"]: (r["current_name"], bool(r["name_known"]))
            for r in db.query("SELECT id, current_name, name_known FROM projects")}


def refresh_plan_status(db: Database, plan_id: str) -> str | None:
    """Recompute a plan's status from its items (does not touch superseded or applying plans).

    applied = every item is verified or skipped (and at least one verified);
    partially_applied = some verified, others not finished; otherwise the status is left as is.
    """
    plan = db.one("SELECT status FROM plans WHERE id = ?", (plan_id,))
    if plan is None:
        return None
    status = plan["status"]
    if status in (PLAN_SUPERSEDED, PLAN_APPLYING):
        return status
    counts = {r["status"]: r["n"] for r in
              db.query("SELECT status, COUNT(*) AS n FROM plan_items WHERE plan_id = ? GROUP BY status", (plan_id,))}
    total = sum(counts.values())
    verified = counts.get(VERIFIED, 0)
    new = status
    if total and verified and verified + counts.get(SKIPPED, 0) == total:
        new = PLAN_APPLIED
    elif verified:
        new = PLAN_PARTIAL
    if new != status:
        with db.tx() as c:
            c.execute("UPDATE plans SET status = ? WHERE id = ?", (new, plan_id))
    return new


def lease_cutoff(seconds: int = APPLY_LEASE_SECONDS) -> str:
    """``utcnow()``-formatted timestamp ``seconds`` ago; a plan claim older than this has expired."""
    t = datetime.now(UTC) - timedelta(seconds=seconds)
    return t.isoformat(timespec="seconds").replace("+00:00", "Z")


def claim_expired(plan: Any, cutoff: str | None = None) -> bool:
    """True for an 'applying' plan whose lease expired (or that has no claim time, e.g. from before 0003)."""
    if plan["status"] != PLAN_APPLYING:
        return False
    claimed = plan["claimed_at"] if "claimed_at" in plan.keys() else None
    return claimed is None or claimed < (cutoff or lease_cutoff())


def sharing_of(project: Any) -> bool | None:
    """Local sharing status of a project row: True shared, False private, None unknown."""
    if project is None:
        return None
    s = (project["sharing_status"] or "unknown").lower()
    return {"shared": True, "private": False}.get(s)


GateStatusFn = Callable[[Database, Any], dict[str, Any]]


def _default_gate_status(db: Database, settings: Any) -> dict[str, Any]:
    try:
        from ..evaluation.gate import release_gate_status  # type: ignore[import-not-found]
    except ImportError:
        return {"open": False, "reasons": ["release gate unavailable (evaluation.gate not installed)"]}
    return release_gate_status(db, settings)


def release_gate(db: Database, settings: Any, gate_status_fn: GateStatusFn | None) -> tuple[bool, list[str]]:
    """(open, reasons) of the release gate. Fail closed: any error or unexpected shape means closed."""
    try:
        st = (gate_status_fn or _default_gate_status)(db, settings)
    except Exception as e:  # noqa: BLE001 - any failure closes the gate
        return False, [f"release gate check failed: {type(e).__name__}"]
    is_open = isinstance(st, dict) and st.get("open") is True
    reasons = [str(r) for r in (st.get("reasons") or [])] if isinstance(st, dict) else []
    return is_open, reasons
