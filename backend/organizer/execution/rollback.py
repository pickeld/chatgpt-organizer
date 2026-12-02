"""Rollback of succeeded operations (spec §19).

Rollback restores the previous project membership (including "no project") or the previous project name, but
only when nothing changed in between: the current state must still equal the operation's ``new_state``.
Otherwise it is a **conflict**, reported for manual resolution, and nothing is written.

* Operations done by hand (adapter ``manual``), or a rollback requested with the manual provider, produce a
  manual instruction: a one-item ``rollback`` plan with a deep link. The operation's ``rollback_status`` becomes
  ``manual_pending``; the next import verifies the item and marks the operation ``rolled_back``.
* Automated operations are rolled back through the provider with the same journal -> write -> verify discipline
  as :func:`executor.apply_plan` (operation type ``rollback``, ``rollback_of`` = the original operation), and the
  same destination checks right before the write (``executor.destination_blocker``): the project written to or
  moved into must exist, be active and be private, and a restored name must not collide with another project.
  A rollback that fails them is refused (``ExecutionRefused``) and must be done by hand.
* The release gate does **not** apply to rollback, deliberately. The gate validates the classifier's calibration,
  i.e. whether the system may *choose* moves on its own. A rollback chooses nothing: it restores the exact state an
  operation replaced, at an explicit per-operation request, and undo must keep working when the gate closes
  (typically right after the classifier turned out to be wrong). It still needs ``rollback_enabled``, ``dry_run``
  off, an authorized enabled adapter, an unchanged current state and the destination checks above.
* A manual rollback whose one-item plan was skipped (or failed / superseded) can be requested again; only an
  open manual rollback item (pending or marked applied) blocks a new request.
"""

from __future__ import annotations

from typing import Any

from ..config import Settings
from ..storage.db import Database, dumps, new_id, utcnow
from . import _provider_protocol as pp
from ._common import MARKED_APPLIED, PENDING, PLAN_READY, get_operation, idempotency_key, project_names
from .deep_links import conversation_link, project_link_from_db
from .executor import (
    ExecutionRefused,
    apply_local_state,
    destination_blocker,
    journal_intent,
    mark_op_succeeded,
    perform_write,
    provider_refusals,
    read_value,
)

_REVERSIBLE = {"move_conversation": "move", "remove_from_project": "move", "rename_project": "rename"}


async def rollback_operation(db: Database, settings: Settings, operation_id: str, provider: Any, *,
                             actor: str) -> dict[str, Any]:
    """Roll back one succeeded operation. Raises :class:`ExecutionRefused` when not allowed.

    Returns ``{"status": "rolled_back"|"manual_pending"|"conflict"|"failed"|"unknown", "operation": {...},
    "rollback_operation": {...}|None, "instruction": {...}|None, "conflict": {...}|None}``.
    """
    op = get_operation(db, operation_id)
    if op is None:
        raise LookupError(f"operation {operation_id} not found")

    reasons: list[str] = []
    if not settings.organizer.execution.rollback_enabled:
        reasons.append("execution.rollback_enabled is off")
    if op["status"] != "succeeded":
        reasons.append(f"operation status is '{op['status']}': only succeeded operations can be rolled back")
    if op["operation_type"] not in _REVERSIBLE:
        reasons.append(f"operation type '{op['operation_type']}' cannot be rolled back")
    kind = _REVERSIBLE.get(op["operation_type"], "move")
    sk = "name" if kind == "rename" else "project_id"
    previous = (op["previous_state"] or {}).get(sk)
    applied = (op["new_state"] or {}).get(sk)
    key = idempotency_key("rollback", op["entity_id"], applied, previous, operation_id)
    if op["rollback_status"] == "rolled_back":
        reasons.append("rollback already rolled_back")
    elif op["rollback_status"] == "manual_pending" and _open_manual_rollback(db, key):
        reasons.append("rollback already manual_pending")
    if reasons:
        db.audit(actor, "rollback.refused", "operation", operation_id, {"reasons": reasons})
        raise ExecutionRefused(reasons)

    manual = op["adapter"] == "manual" or pp.is_manual_provider(provider)

    if manual:
        known, current = _local_state(db, kind, op["entity_id"])
    else:
        refusals = provider_refusals(settings, provider, _caps(kind, previous))
        if refusals:
            db.audit(actor, "rollback.refused", "operation", operation_id, {"reasons": refusals})
            raise ExecutionRefused(refusals)
        try:
            known, current = await read_value(provider, kind, op["entity_id"])
        except Exception as e:  # noqa: BLE001
            db.audit(actor, "rollback.read_failed", "operation", operation_id, {"error": type(e).__name__})
            return _result(db, operation_id, "failed", error=f"current state read failed: {type(e).__name__}")

    prior = db.one("SELECT * FROM operations WHERE idempotency_key = ?", (key,))

    # Already back in the previous state (user reverted it, or an uncertain rollback actually happened).
    if known and current == previous:
        if prior is not None and prior["status"] in ("intent", "applying", "verifying", "unknown"):
            mark_op_succeeded(db, prior["id"], reconciled=True)
        _set_rollback(db, operation_id, op_status="rolled_back", rollback_status="rolled_back")
        db.audit(actor, "operation.rolled_back", "operation", operation_id,
                 {"via": "already_in_previous_state", "rollback_operation_id": prior["id"] if prior else None})
        return _result(db, operation_id, "rolled_back", rollback_op_id=prior["id"] if prior else None)

    if not known or current != applied:
        conflict = {"expected_current": applied, "actual_current": current if known else None,
                    "current_known": known, "previous": previous,
                    "message": "state changed since the operation (or is unknown); resolve manually"}
        _set_rollback(db, operation_id, rollback_status="conflict")
        db.audit(actor, "rollback.conflict", "operation", operation_id, conflict)
        return _result(db, operation_id, "conflict", conflict=conflict)

    if manual:
        instruction = _manual_instruction(db, op, kind, applied, previous, key, actor)
        _set_rollback(db, operation_id, rollback_status="manual_pending")
        db.audit(actor, "rollback.manual_pending", "operation", operation_id,
                 {"plan_id": instruction["plan_id"], "item_id": instruction["item_id"]})
        return _result(db, operation_id, "manual_pending", instruction=instruction)

    # Same destination checks as the apply path, on fresh provider state, before anything is journaled.
    blocker = await destination_blocker(db, provider, kind=kind,
                                        project_id=previous if kind == "move" else op["entity_id"],
                                        new_name=previous if kind == "rename" else None)
    if blocker is not None:
        refusal = [f"automated rollback blocked: {blocker[1]}; restore it by hand if it is still wanted"]
        db.audit(actor, "rollback.refused", "operation", operation_id, {"reasons": refusal})
        raise ExecutionRefused(refusal)

    # Automated rollback: journal -> write previous state -> verify.
    rb_id = journal_intent(db, provider, item_id=None, key=key, op_type="rollback", kind=kind,
                           entity_id=op["entity_id"], previous=current, new=previous, rollback_of=operation_id,
                           existing_op_id=prior["id"] if prior else None, actor=actor)
    out = await perform_write(db, settings, provider, op_id=rb_id, kind=kind, entity_id=op["entity_id"],
                              new_value=previous, actor=actor)
    if out.status == "succeeded":
        apply_local_state(db, None, kind, op["entity_id"], previous)
        _set_rollback(db, operation_id, op_status="rolled_back", rollback_status="rolled_back")
        db.audit(actor, "operation.rolled_back", "operation", operation_id,
                 {"via": pp.provider_name(provider), "rollback_operation_id": rb_id})
        return _result(db, operation_id, "rolled_back", rollback_op_id=rb_id)
    status = "unknown" if out.status == "unknown" else "failed"
    _set_rollback(db, operation_id, rollback_status=status)
    db.audit(actor, f"rollback.{status}", "operation", operation_id, {"error": out.error,
                                                                       "rollback_operation_id": rb_id})
    return _result(db, operation_id, status, rollback_op_id=rb_id, error=out.error)


def _open_manual_rollback(db: Database, key: str) -> bool:
    """A manual rollback item for this operation is still open (pending or marked applied, not yet verified)."""
    return db.scalar("SELECT 1 FROM plan_items WHERE idempotency_key = ? AND status IN (?, ?) LIMIT 1",
                     (key, PENDING, MARKED_APPLIED)) is not None


def _caps(kind: str, previous: str | None) -> list[str]:
    if kind == "rename":
        return ["read", "rename_project", "verify"]
    return ["read", "move_conversation" if previous else "remove_from_project", "verify"]


def _local_state(db: Database, kind: str, entity_id: str) -> tuple[bool, str | None]:
    """Current state per the local inventory (latest import plus verified writes)."""
    if kind == "rename":
        row = db.one("SELECT current_name, name_known FROM projects WHERE id = ?", (entity_id,))
        if row is None or not row["name_known"]:
            return False, None
        return True, row["current_name"]
    row = db.one("SELECT current_project_id, membership_known FROM conversations WHERE id = ?", (entity_id,))
    if row is None or not row["membership_known"]:
        return False, None
    return True, row["current_project_id"]


def _set_rollback(db: Database, operation_id: str, *, rollback_status: str, op_status: str | None = None) -> None:
    with db.tx() as c:
        if op_status:
            c.execute("UPDATE operations SET status = ?, rollback_status = ? WHERE id = ?",
                      (op_status, rollback_status, operation_id))
        else:
            c.execute("UPDATE operations SET rollback_status = ? WHERE id = ?", (rollback_status, operation_id))


def _manual_instruction(db: Database, op: dict[str, Any], kind: str, applied: str | None, previous: str | None,
                        key: str, actor: str) -> dict[str, Any]:
    """Create a one-item rollback plan the user applies by hand; return the instruction."""
    names = project_names(db)

    def pname(pid: str | None) -> str:
        if not pid:
            return "no project"
        return names.get(pid, (pid, False))[0]

    entity = op["entity_id"]
    if kind == "rename":
        link = project_link_from_db(db, entity)
        text = f'Rename the project "{applied}" back to "{previous}".'
    else:
        try:
            link = conversation_link(entity)
        except ValueError:
            link = None
        title = db.scalar("SELECT title FROM conversations WHERE id = ?", (entity,)) or entity
        if previous:
            text = f'Open the conversation "{title}" and move it from "{pname(applied)}" back to "{pname(previous)}".'
        else:
            text = f'Open the conversation "{title}" and remove it from the project "{pname(applied)}".'
        if link:
            text += f" {link}"

    plan_id, item_id, now = new_id("plan"), new_id("item"), utcnow()
    with db.tx() as c:
        c.execute(
            "INSERT INTO plans (id, created_at, mode, status, snapshot_id, summary, config, kind) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (plan_id, now, "dry_run", PLAN_READY, None,
             dumps({"items": 1, "kind": "rollback", "operation_id": op["id"]}), dumps({}), "rollback"),
        )
        c.execute(
            "INSERT INTO plan_items (id, plan_id, seq, kind, entity_id, from_value, to_value, confidence, result_id, "
            "reason, evidence, idempotency_key, deep_link, status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (item_id, plan_id, 1, kind, entity, applied, previous, None, None, f"rollback of {op['id']}",
             dumps([{"rollback_of": op["id"]}]), key, link, PENDING),
        )
    db.audit(actor, "plan.generated", "plan", plan_id, {"kind": "rollback", "operation_id": op["id"]})
    return {"plan_id": plan_id, "item_id": item_id, "kind": kind, "entity_id": entity, "from_value": applied,
            "to_value": previous, "deep_link": link, "text": text}


def _result(db: Database, operation_id: str, status: str, *, rollback_op_id: str | None = None,
            instruction: dict[str, Any] | None = None, conflict: dict[str, Any] | None = None,
            error: str | None = None) -> dict[str, Any]:
    return {
        "status": status,
        "operation": get_operation(db, operation_id),
        "rollback_operation": get_operation(db, rollback_op_id) if rollback_op_id else None,
        "instruction": instruction,
        "conflict": conflict,
        "error": error,
    }


__all__ = ["rollback_operation"]
