"""Plan execution (spec §7, §15, §19): the only code that changes account state.

Two write paths:

* **Manual** (default). The user applies plan items by hand from the checklist, marks them with
  :func:`mark_item`, and the next import verifies them with :func:`verify_against_snapshot` (postcondition):
  only then is an item ``verified`` and an ``operations`` row (adapter ``manual``) written.
* **Automated** (:func:`apply_plan`). Refused unless ``execution.dry_run`` is off, the provider is an enabled,
  authorized (non-manual) adapter with the needed capabilities, and the release gate is open. Each item is
  re-read from the provider, its intent journaled durably *before* the write, written, re-read and marked
  successful only after the postcondition holds. An uncertain outcome stops the batch; the next run reconciles
  by reading state before any retry, so a re-run never duplicates an operation.

Every state change writes ``audit_log`` with the given actor.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..config import Settings
from ..storage.db import Database, dumps, loads, new_id, utcnow
from . import _provider_protocol as pp
from ._common import (
    FAILED,
    MARKED_APPLIED,
    PENDING,
    PLAN_APPLIED,
    PLAN_APPLYING,
    PLAN_PARTIAL,
    PLAN_READY,
    SKIPPED,
    STALE,
    UNKNOWN,
    VERIFIED,
    get_item,
    get_operation,
    item_dict,
    refresh_plan_status,
)

GateStatusFn = Callable[[Database, Settings], dict[str, Any]]

MARKABLE_STATUSES = (MARKED_APPLIED, SKIPPED, PENDING)
_IN_FLIGHT = ("intent", "applying", "verifying", "unknown")


class ExecutionRefused(Exception):  # noqa: N818 - name is part of the documented contract
    """Raised when an execution request must not run. ``reasons`` lists every failed precondition."""

    def __init__(self, reasons: list[str]):
        self.reasons = list(reasons)
        super().__init__("; ".join(self.reasons) or "execution refused")


# --------------------------------------------------------------------------- manual path


def mark_item(db: Database, plan_id: str, item_id: str, status: str, *, actor: str) -> dict[str, Any]:
    """Record the user's manual progress on a plan item (``marked_applied`` | ``skipped`` | ``pending``).

    Never sets ``verified``: only a later snapshot (or a verified automated write) does. Raises ``ValueError``
    for a disallowed status / transition and ``LookupError`` when the item is not in the plan.
    """
    if status not in MARKABLE_STATUSES:
        raise ValueError(f"status must be one of {', '.join(MARKABLE_STATUSES)}")
    row = db.one("SELECT * FROM plan_items WHERE id = ? AND plan_id = ?", (item_id, plan_id))
    if row is None:
        raise LookupError(f"plan item {item_id} not found in plan {plan_id}")
    current = row["status"]
    if current == VERIFIED:
        raise ValueError("item is already verified; its state comes from the account, not from a mark")
    if current == UNKNOWN:
        raise ValueError("item has an automated operation with an unknown outcome; re-run apply to reconcile it")
    now = utcnow()
    marked_at = now if status == MARKED_APPLIED else (None if status == PENDING else row["marked_at"])
    with db.tx() as c:
        c.execute("UPDATE plan_items SET status = ?, marked_at = ?, status_reason = NULL WHERE id = ?",
                  (status, marked_at, item_id))
    db.audit(actor, "plan_item.marked", "plan_item", item_id,
             {"plan_id": plan_id, "from": current, "to": status, "kind": row["kind"], "entity_id": row["entity_id"]})
    refresh_plan_status(db, plan_id)
    out = get_item(db, item_id)
    assert out is not None
    return out


def verify_against_snapshot(db: Database, snapshot_id: str, *, actor: str = "system") -> dict[str, Any]:
    """Check manual (``marked_applied``) and still ``pending`` items against a snapshot (postcondition).

    move: the snapshot's membership equals ``to_value`` -> ``verified`` (+ a succeeded ``manual`` operation);
    a different known membership fails a ``marked_applied`` item (a pending one stays pending); unknown
    membership leaves the item as it is. rename: ``verified`` once the project's current (known) name equals
    ``to_value``; otherwise unchanged (the export has no project names).
    """
    if db.one("SELECT id FROM snapshots WHERE id = ?", (snapshot_id,)) is None:
        raise LookupError(f"snapshot {snapshot_id} not found")
    report: dict[str, Any] = {"snapshot_id": snapshot_id, "checked": 0, "verified": 0, "failed": 0,
                              "unchanged": 0, "unknown": 0, "verified_items": [], "failed_items": []}
    rows = db.query(
        "SELECT pi.* FROM plan_items pi JOIN plans p ON p.id = pi.plan_id "
        "WHERE pi.status IN (?, ?) ORDER BY p.created_at, pi.seq", (MARKED_APPLIED, PENDING))
    touched_plans: set[str] = set()
    for row in rows:
        item = item_dict(row)
        assert item is not None
        report["checked"] += 1
        if item["kind"] == "move":
            snap = db.one("SELECT project_id, membership_known FROM snapshot_conversations "
                          "WHERE snapshot_id = ? AND conversation_id = ?", (snapshot_id, item["entity_id"]))
            if snap is None or not snap["membership_known"]:
                report["unknown"] += 1
                continue
            actual = snap["project_id"]
            if actual == item["to_value"]:
                _verify_manual(db, item, snapshot_id, actor)
                report["verified"] += 1
                report["verified_items"].append(item["id"])
                touched_plans.add(item["plan_id"])
            elif item["status"] == MARKED_APPLIED:
                reason = (f"snapshot {snapshot_id} shows membership {actual or 'none'}, "
                          f"expected {item['to_value'] or 'none'}")
                _set_item_status(db, item, FAILED, reason, actor, snapshot_id=snapshot_id)
                report["failed"] += 1
                report["failed_items"].append(item["id"])
                touched_plans.add(item["plan_id"])
            else:
                report["unchanged"] += 1
        elif item["kind"] == "rename":
            proj = db.one("SELECT current_name, name_known FROM projects WHERE id = ?", (item["entity_id"],))
            if proj is not None and proj["name_known"] and proj["current_name"] == item["to_value"]:
                _verify_manual(db, item, snapshot_id, actor)
                report["verified"] += 1
                report["verified_items"].append(item["id"])
                touched_plans.add(item["plan_id"])
            else:
                report["unchanged"] += 1
    for pid in touched_plans:
        refresh_plan_status(db, pid)
    db.audit(actor, "plan.verified_against_snapshot", "snapshot", snapshot_id,
             {k: v for k, v in report.items() if not k.endswith("_items")})
    return report


def _state_key(kind: str) -> str:
    return "name" if kind == "rename" else "project_id"


def _op_type(item: dict[str, Any]) -> str:
    if _rollback_of(item):
        return "rollback"
    if item["kind"] == "rename":
        return "rename_project"
    return "move_conversation" if item["to_value"] else "remove_from_project"


def _rollback_of(item: dict[str, Any]) -> str | None:
    for ev in item.get("evidence") or []:
        if isinstance(ev, dict) and ev.get("rollback_of"):
            return str(ev["rollback_of"])
    return None


def _verify_manual(db: Database, item: dict[str, Any], snapshot_id: str, actor: str) -> None:
    """Item verified by a snapshot: write/refresh its ``manual`` operation row and the item."""
    now = utcnow()
    key = _state_key(item["kind"])
    rollback_of = _rollback_of(item)
    with db.tx() as c:
        existing = c.execute("SELECT id, status FROM operations WHERE idempotency_key = ?",
                             (item["idempotency_key"],)).fetchone()
        op_id = existing["id"] if existing else new_id("op")
        if existing is None:
            c.execute(
                "INSERT INTO operations (id, idempotency_key, plan_item_id, operation_type, entity_id, adapter, "
                "previous_state, new_state, status, rollback_status, created_at, executed_at, verified_at, "
                "rollback_of) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (op_id, item["idempotency_key"], item["id"], _op_type(item), item["entity_id"], "manual",
                 dumps({key: item["from_value"]}), dumps({key: item["to_value"]}), "succeeded",
                 None if rollback_of else "possible", now, item["marked_at"] or now, now, rollback_of),
            )
        elif existing["status"] != "succeeded":
            c.execute(
                "UPDATE operations SET adapter = 'manual', status = 'succeeded', error = NULL, plan_item_id = ?, "
                "previous_state = ?, new_state = ?, executed_at = COALESCE(executed_at, ?), verified_at = ?, "
                "rollback_status = ? WHERE id = ?",
                (item["id"], dumps({key: item["from_value"]}), dumps({key: item["to_value"]}),
                 item["marked_at"] or now, now, None if rollback_of else "possible", op_id),
            )
        c.execute("UPDATE plan_items SET status = ?, verified_at = ?, operation_id = ?, status_reason = ? "
                  "WHERE id = ?", (VERIFIED, now, op_id, f"verified by snapshot {snapshot_id}", item["id"]))
        if rollback_of:
            c.execute("UPDATE operations SET status = 'rolled_back', rollback_status = 'rolled_back' WHERE id = ?",
                      (rollback_of,))
        if item["kind"] == "rename":
            c.execute("UPDATE name_proposals SET status = 'applied' WHERE project_id = ? AND status = 'approved' "
                      "AND proposed_name = ?", (item["entity_id"], item["to_value"]))
    db.audit(actor, "plan_item.verified", "plan_item", item["id"],
             {"plan_id": item["plan_id"], "operation_id": op_id, "adapter": "manual", "snapshot_id": snapshot_id,
              "kind": item["kind"], "entity_id": item["entity_id"], "to": item["to_value"]})
    if rollback_of:
        db.audit(actor, "operation.rolled_back", "operation", rollback_of,
                 {"via": "manual", "rollback_operation_id": op_id})


def _set_item_status(db: Database, item: dict[str, Any], status: str, reason: str | None, actor: str,
                     **details: Any) -> None:
    with db.tx() as c:
        c.execute("UPDATE plan_items SET status = ?, status_reason = ? WHERE id = ?", (status, reason, item["id"]))
    db.audit(actor, f"plan_item.{status}", "plan_item", item["id"],
             {"plan_id": item["plan_id"], "from": item["status"], "reason": reason, **details})


# --------------------------------------------------------------------------- automated path


def _default_gate_status(db: Database, settings: Settings) -> dict[str, Any]:
    try:
        from ..evaluation.gate import release_gate_status  # type: ignore[import-not-found]
    except ImportError:
        return {"open": False, "reasons": ["release gate unavailable (evaluation.gate not installed)"]}
    return release_gate_status(db, settings)


def _gate(db: Database, settings: Settings, gate_status_fn: GateStatusFn | None) -> tuple[bool, list[str]]:
    """Fail closed: any error or unexpected shape means the gate is closed."""
    try:
        st = (gate_status_fn or _default_gate_status)(db, settings)
    except Exception as e:  # noqa: BLE001 - any failure closes the gate
        return False, [f"release gate check failed: {type(e).__name__}"]
    is_open = isinstance(st, dict) and st.get("open") is True
    reasons = [str(r) for r in (st.get("reasons") or [])] if isinstance(st, dict) else []
    return is_open, reasons


def required_capabilities(items: list[dict[str, Any]]) -> list[str]:
    """Capabilities a provider needs to execute these items (always ``read`` and ``verify``)."""
    caps = {"read", "verify"}
    for it in items:
        if it["kind"] == "rename":
            caps.add("rename_project")
        elif it["to_value"]:
            caps.add("move_conversation")
        else:
            caps.add("remove_from_project")
    return sorted(caps)


def provider_refusals(settings: Settings, provider: Any, capabilities: list[str]) -> list[str]:
    """Reasons an automated write through ``provider`` is not allowed (empty = allowed)."""
    reasons: list[str] = []
    ex = settings.organizer.execution
    if ex.dry_run:
        reasons.append("execution.dry_run is on: only the manual checklist is available")
    if provider is None:
        reasons.append("no write provider configured")
        return reasons
    name = pp.provider_name(provider)
    if ex.require_authorized_adapter and pp.is_manual_provider(provider):
        reasons.append(f"provider '{name}' is the manual path, not an authorized automated adapter")
    if not pp.provider_enabled(provider):
        reasons.append(f"provider '{name}' is not enabled")
    missing = [c for c in capabilities if not pp.has_capability(provider, c)]
    if missing:
        reasons.append(f"provider '{name}' lacks capabilities: {', '.join(missing)}")
    return reasons


async def apply_plan(
    db: Database,
    settings: Settings,
    plan_id: str,
    provider: Any,
    *,
    actor: str,
    gate_status_fn: GateStatusFn | None = None,
) -> dict[str, Any]:
    """Execute a plan through an automated provider. Raises :class:`ExecutionRefused` with every reason.

    Accepts plans in status ``ready`` or ``partially_applied`` (to resume a stopped batch). Processes at most
    ``execution.max_operations_per_batch`` items, in plan order.
    """
    plan = db.one("SELECT * FROM plans WHERE id = ?", (plan_id,))
    if plan is None:
        raise LookupError(f"plan {plan_id} not found")
    items = [item_dict(r) for r in db.query(
        "SELECT * FROM plan_items WHERE plan_id = ? AND status IN (?, ?) ORDER BY seq", (plan_id, PENDING, UNKNOWN))]
    todo: list[dict[str, Any]] = [i for i in items if i is not None]

    reasons = provider_refusals(settings, provider, required_capabilities(todo))
    if not settings.organizer.conversations.auto_move and any(i["reason"] == "auto-move" for i in todo):
        reasons.append("conversations.auto_move is off: auto-move items need the manual checklist")
    gate_open, gate_reasons = _gate(db, settings, gate_status_fn)
    if not gate_open:
        reasons.append("release gate closed" + (f": {'; '.join(gate_reasons)}" if gate_reasons else ""))
    if plan["status"] not in (PLAN_READY, PLAN_PARTIAL):
        reasons.append(f"plan status is '{plan['status']}', expected 'ready'")
    if reasons:
        db.audit(actor, "plan.apply_refused", "plan", plan_id, {"reasons": reasons})
        raise ExecutionRefused(reasons)

    ex = settings.organizer.execution
    limit = max(0, ex.max_operations_per_batch)
    name = pp.provider_name(provider)
    with db.tx() as c:  # claim the plan atomically: two concurrent applies cannot both run it
        claimed = c.execute("UPDATE plans SET status = ? WHERE id = ? AND status IN (?, ?)",
                            (PLAN_APPLYING, plan_id, PLAN_READY, PLAN_PARTIAL)).rowcount
    if claimed != 1:
        reasons = ["plan is already being applied"]
        db.audit(actor, "plan.apply_refused", "plan", plan_id, {"reasons": reasons})
        raise ExecutionRefused(reasons)
    db.audit(actor, "plan.apply_started", "plan", plan_id, {"adapter": name, "items": len(todo), "limit": limit})

    report: dict[str, Any] = {"plan_id": plan_id, "adapter": name, "processed": 0, "succeeded": 0,
                              "already_satisfied": 0, "duplicates_skipped": 0, "stale": 0, "failed": 0,
                              "unknown": 0, "deferred": 0, "stopped": False, "stop_reason": None, "items": []}
    try:
        for idx, item in enumerate(todo):
            if report["processed"] >= limit:
                report["deferred"] += len(todo) - idx
                break
            report["processed"] += 1
            res = await _apply_item(db, settings, provider, item, actor=actor)
            report[res.counter] += 1
            report["items"].append({"item_id": item["id"], "status": res.item_status,
                                    "operation_id": res.operation_id, "reason": res.reason})
            if res.stop:
                report["stopped"] = True
                report["stop_reason"] = res.reason
                report["deferred"] += len(todo) - idx - 1
                break
    finally:
        final = _final_plan_status(db, plan_id)
        with db.tx() as c:
            c.execute("UPDATE plans SET status = ? WHERE id = ?", (final, plan_id))
        report["plan_status"] = final
        db.audit(actor, "plan.apply_finished", "plan", plan_id,
                 {k: v for k, v in report.items() if k != "items"})
    return report


def _final_plan_status(db: Database, plan_id: str) -> str:
    counts = {r["status"]: r["n"] for r in db.query(
        "SELECT status, COUNT(*) AS n FROM plan_items WHERE plan_id = ? GROUP BY status", (plan_id,))}
    total = sum(counts.values())
    done = counts.get(VERIFIED, 0) + counts.get(SKIPPED, 0)
    if total and done == total:
        return PLAN_APPLIED
    if counts.get(VERIFIED, 0) == 0 and counts.get(PENDING, 0) == total:
        return PLAN_READY
    return PLAN_PARTIAL


@dataclass
class _ItemResult:
    item_status: str
    counter: str
    reason: str | None = None
    operation_id: str | None = None
    stop: bool = False


@dataclass
class WriteOutcome:
    """Result of :func:`perform_write` (journaled intent -> provider write -> verified postcondition)."""

    status: str              # succeeded | failed | stale | unknown | deferred
    error: str | None = None
    stop: bool = False


async def read_value(provider: Any, kind: str, entity_id: str) -> tuple[bool, str | None]:
    """Fresh provider read: ``(known, value)``. move -> membership project id; rename -> project name."""
    if kind == "rename":
        name = pp.project_name(await pp.call(provider.get_project, entity_id))
        return name is not None, name
    return pp.conversation_membership(await pp.call(provider.get_conversation, entity_id))


def _classify_read_error(e: Exception, settings: Settings) -> tuple[str, str, bool]:
    """(item status, counter, stop) for an exception raised by a provider read."""
    stop_unexpected = settings.organizer.execution.stop_on_unexpected_error
    if isinstance(e, pp.StaleState):
        return STALE, "stale", False
    if isinstance(e, pp.PermissionDenied | pp.CapabilityNotSupported):
        return FAILED, "failed", True
    if isinstance(e, pp.RateLimited):
        return PENDING, "deferred", True
    return PENDING, "failed", stop_unexpected


async def _apply_item(db: Database, settings: Settings, provider: Any, item: dict[str, Any], *,
                      actor: str) -> _ItemResult:
    kind, entity, frm, to = item["kind"], item["entity_id"], item["from_value"], item["to_value"]
    op = db.one("SELECT * FROM operations WHERE idempotency_key = ?", (item["idempotency_key"],))

    # 1. Idempotency: the same operation already succeeded (e.g. a crash after the write).
    if op is not None and op["status"] == "succeeded":
        _finish_item(db, item, VERIFIED, "already executed (same idempotency key)", actor, operation_id=op["id"])
        return _ItemResult(VERIFIED, "duplicates_skipped", "already executed", op["id"])
    if op is not None and op["status"] == "rolled_back":
        _finish_item(db, item, SKIPPED, "operation was rolled back; not re-applied", actor, operation_id=op["id"])
        return _ItemResult(SKIPPED, "duplicates_skipped", "rolled back earlier", op["id"])

    # 2. Fresh source state from the provider.
    try:
        known, current = await read_value(provider, kind, entity)
    except Exception as e:  # noqa: BLE001 - classified below
        status, counter, stop = _classify_read_error(e, settings)
        reason = f"fresh read failed: {type(e).__name__}"
        if status != PENDING:
            _finish_item(db, item, status, reason, actor)
        else:
            db.audit(actor, "plan_item.read_failed", "plan_item", item["id"], {"error": type(e).__name__})
        return _ItemResult(status, counter, reason, stop=stop)
    if not known:
        reason = "current state unknown at the provider (not found or membership not reported)"
        _finish_item(db, item, STALE, reason, actor)
        return _ItemResult(STALE, "stale", reason)

    # 3. Reconcile an earlier uncertain attempt before any retry.
    if op is not None and op["status"] in _IN_FLIGHT:
        prev_val = (loads(op["previous_state"], {}) or {}).get(_state_key(kind))
        if current == to:
            mark_op_succeeded(db, op["id"], reconciled=True)
            apply_local_state(db, item, kind, entity, to)
            _finish_item(db, item, VERIFIED, "reconciled: postcondition already holds", actor,
                         operation_id=op["id"], verified=True)
            db.audit(actor, "operation.reconciled", "operation", op["id"], {"outcome": "succeeded"})
            return _ItemResult(VERIFIED, "succeeded", "reconciled", op["id"])
        if current != prev_val:
            _mark_op(db, op["id"], "failed", "reconcile: state matches neither previous nor expected state")
            _finish_item(db, item, STALE, "state changed since the uncertain attempt", actor, operation_id=op["id"])
            db.audit(actor, "operation.reconciled", "operation", op["id"], {"outcome": "conflict"})
            return _ItemResult(STALE, "stale", "conflict after uncertain attempt", op["id"])
        db.audit(actor, "operation.reconciled", "operation", op["id"], {"outcome": "not_applied_retrying"})

    # 4. Already in the target state (e.g. the user did it by hand): nothing to write.
    if current == to:
        _finish_item(db, item, VERIFIED, "already in the expected state; no write", actor, verified=True)
        return _ItemResult(VERIFIED, "already_satisfied", "already in expected state")
    if current != frm:
        reason = f"source changed: expected {frm or 'none'}, found {current or 'none'}"
        _finish_item(db, item, STALE, reason, actor)
        return _ItemResult(STALE, "stale", reason)

    # 5. Pre-write policy checks on fresh destination state.
    blocker = await _prewrite_blocker(db, provider, item)
    if blocker is not None:
        status, why = blocker
        _finish_item(db, item, status, why, actor)
        return _ItemResult(status, "stale" if status == STALE else "failed", why)

    # 6. Journal intent durably, then write, then verify.
    op_id = journal_intent(db, provider, item_id=item["id"], key=item["idempotency_key"], op_type=_op_type(item),
                           kind=kind, entity_id=entity, previous=current, new=to,
                           rollback_of=_rollback_of(item), existing_op_id=op["id"] if op else None, actor=actor)
    with db.tx() as c:
        c.execute("UPDATE plan_items SET operation_id = ? WHERE id = ?", (op_id, item["id"]))
    out = await perform_write(db, settings, provider, op_id=op_id, kind=kind, entity_id=entity, new_value=to,
                              actor=actor)
    if out.status == "succeeded":
        apply_local_state(db, item, kind, entity, to)
        _finish_item(db, item, VERIFIED, None, actor, operation_id=op_id, verified=True)
        return _ItemResult(VERIFIED, "succeeded", None, op_id)
    status = {"unknown": UNKNOWN, "stale": STALE, "deferred": PENDING}.get(out.status, FAILED)
    if status == PENDING:
        db.audit(actor, "plan_item.deferred", "plan_item", item["id"], {"reason": out.error})
    else:
        _finish_item(db, item, status, out.error, actor, operation_id=op_id)
    counter = {"unknown": "unknown", "stale": "stale", "deferred": "deferred"}.get(out.status, "failed")
    return _ItemResult(status, counter, out.error, op_id, stop=out.stop)


async def _prewrite_blocker(db: Database, provider: Any, item: dict[str, Any]) -> tuple[str, str] | None:
    """Spec §7/§19: destination exists and is private, content unchanged since classification."""
    kind = item["kind"]
    if kind == "move" and item["result_id"]:
        row = db.one("SELECT cr.content_hash AS rh, c.content_hash AS ch FROM classification_results cr "
                     "JOIN conversations c ON c.id = cr.conversation_id WHERE cr.id = ?", (item["result_id"],))
        if row is not None and row["rh"] != row["ch"]:
            return STALE, "conversation content changed since classification"
    project_id = item["to_value"] if kind == "move" else item["entity_id"]
    if not project_id:
        return None  # removal from a project: no destination
    try:
        proj = await pp.call(provider.get_project, project_id)
    except pp.StaleState:
        return STALE, "destination project changed"
    except Exception as e:  # noqa: BLE001
        return FAILED, f"destination read failed: {type(e).__name__}"
    if proj is None:
        return STALE, "destination project not found"
    local = db.one("SELECT sharing_status, is_active FROM projects WHERE id = ?", (project_id,))
    if local is not None and not local["is_active"]:
        return FAILED, "project is inactive"
    sharing = pp.project_sharing(proj) or (local["sharing_status"] if local is not None else None) or "unknown"
    if sharing == "shared":
        return FAILED, "project is shared: never changed automatically"
    if sharing != "private":
        return FAILED, "project sharing status unknown: automated writes blocked"
    if kind == "rename":
        clash = db.one("SELECT id FROM projects WHERE id != ? AND lower(current_name) = lower(?)",
                       (project_id, item["to_value"]))
        if clash is not None:
            return FAILED, "new name collides with another project"
    return None


def journal_intent(db: Database, provider: Any, *, item_id: str | None, key: str, op_type: str, kind: str,
                   entity_id: str, previous: str | None, new: str | None, rollback_of: str | None,
                   existing_op_id: str | None, actor: str) -> str:
    """Durably record the intent (and old state) before the provider is called. Returns the operation id."""
    sk = _state_key(kind)
    now = utcnow()
    op_id = existing_op_id or new_id("op")
    with db.tx() as c:
        if existing_op_id is None:
            c.execute(
                "INSERT INTO operations (id, idempotency_key, plan_item_id, operation_type, entity_id, adapter, "
                "previous_state, new_state, status, created_at, rollback_of) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (op_id, key, item_id, op_type, entity_id, pp.provider_name(provider), dumps({sk: previous}),
                 dumps({sk: new}), "intent", now, rollback_of),
            )
        else:
            c.execute(
                "UPDATE operations SET status = 'intent', error = NULL, adapter = ?, previous_state = ?, "
                "new_state = ?, plan_item_id = COALESCE(?, plan_item_id) WHERE id = ?",
                (pp.provider_name(provider), dumps({sk: previous}), dumps({sk: new}), item_id, op_id),
            )
    db.audit(actor, "operation.intent", "operation", op_id,
             {"type": op_type, "entity_id": entity_id, "previous": previous, "new": new,
              "adapter": pp.provider_name(provider), "plan_item_id": item_id})
    return op_id


async def perform_write(db: Database, settings: Settings, provider: Any, *, op_id: str, kind: str,
                        entity_id: str, new_value: str | None, actor: str) -> WriteOutcome:
    """Call the provider write for a journaled operation, verify the postcondition and record the outcome."""
    stop_unexpected = settings.organizer.execution.stop_on_unexpected_error
    attempt_id = new_id("att")
    with db.tx() as c:
        n = c.execute("SELECT COUNT(*) FROM operation_attempts WHERE operation_id = ?", (op_id,)).fetchone()[0]
        c.execute("INSERT INTO operation_attempts (id, operation_id, attempt, started_at) VALUES (?,?,?,?)",
                  (attempt_id, op_id, n + 1, utcnow()))
        c.execute("UPDATE operations SET status = 'applying' WHERE id = ?", (op_id,))
    db.audit(actor, "operation.applying", "operation", op_id, {"attempt": n + 1})

    try:
        if kind == "rename":
            await pp.call(provider.rename_project, entity_id, new_value)
        elif new_value:
            await pp.call(provider.move_conversation, entity_id, new_value)
        else:
            await pp.call(provider.remove_from_project, entity_id)
    except pp.UnknownOutcome as e:
        return _record_failure(db, op_id, attempt_id, "unknown", "unknown", f"unknown outcome: {_msg(e)}",
                               actor, stop=stop_unexpected)
    except pp.StaleState as e:
        return _record_failure(db, op_id, attempt_id, "failed", "stale", f"stale state: {_msg(e)}", actor)
    except pp.RateLimited as e:
        return _record_failure(db, op_id, attempt_id, "failed", "deferred", f"rate limited: {_msg(e)}", actor,
                               stop=True)
    except (pp.PermissionDenied, pp.CapabilityNotSupported) as e:
        return _record_failure(db, op_id, attempt_id, "failed", "failed", f"{type(e).__name__}: {_msg(e)}",
                               actor, stop=True)
    except pp.ProviderError as e:
        return _record_failure(db, op_id, attempt_id, "failed", "failed", f"provider error: {_msg(e)}", actor)
    except Exception as e:  # noqa: BLE001 - an unexpected error after calling a write: outcome unknown
        return _record_failure(db, op_id, attempt_id, "unknown", "unknown",
                               f"unexpected error during write: {type(e).__name__}", actor, stop=stop_unexpected)

    executed = utcnow()
    with db.tx() as c:
        c.execute("UPDATE operations SET status = 'verifying', executed_at = ? WHERE id = ?", (executed, op_id))
    if settings.organizer.execution.verify_after_operation:
        try:
            known, value = await read_value(provider, kind, entity_id)
        except Exception as e:  # noqa: BLE001
            return _record_failure(db, op_id, attempt_id, "unknown", "unknown",
                                   f"postcondition read failed: {type(e).__name__}", actor, stop=stop_unexpected)
        if not known or value != new_value:
            return _record_failure(db, op_id, attempt_id, "unknown", "unknown",
                                   "postcondition not observed after the write", actor, stop=stop_unexpected)
    mark_op_succeeded(db, op_id)
    with db.tx() as c:
        c.execute("UPDATE operation_attempts SET finished_at = ?, outcome = 'ok' WHERE id = ?", (utcnow(), attempt_id))
    db.audit(actor, "operation.succeeded", "operation", op_id, {"entity_id": entity_id, "new": new_value})
    return WriteOutcome("succeeded")


def _msg(e: Exception) -> str:
    # Provider messages may echo request data; keep them short.
    return (str(e) or type(e).__name__)[:200]


def _record_failure(db: Database, op_id: str, attempt_id: str, op_status: str, outcome: str, error: str,
                    actor: str, *, stop: bool = False) -> WriteOutcome:
    attempt_outcome = {"unknown": "unknown", "deferred": "error", "stale": "error"}.get(outcome, "error")
    with db.tx() as c:
        c.execute("UPDATE operations SET status = ?, error = ? WHERE id = ?", (op_status, error, op_id))
        c.execute("UPDATE operation_attempts SET finished_at = ?, outcome = ?, error = ? WHERE id = ?",
                  (utcnow(), attempt_outcome, error, attempt_id))
    db.audit(actor, f"operation.{op_status}", "operation", op_id, {"error": error, "stop": stop})
    return WriteOutcome(outcome, error, stop)


def _mark_op(db: Database, op_id: str, status: str, error: str | None = None) -> None:
    with db.tx() as c:
        c.execute("UPDATE operations SET status = ?, error = ? WHERE id = ?", (status, error, op_id))


def mark_op_succeeded(db: Database, op_id: str, *, reconciled: bool = False) -> None:
    now = utcnow()
    with db.tx() as c:
        row = c.execute("SELECT rollback_of FROM operations WHERE id = ?", (op_id,)).fetchone()
        c.execute("UPDATE operations SET status = 'succeeded', error = ?, verified_at = ?, "
                  "executed_at = COALESCE(executed_at, ?), rollback_status = ? WHERE id = ?",
                  ("reconciled after uncertain outcome" if reconciled else None, now, now,
                   None if row and row["rollback_of"] else "possible", op_id))


def apply_local_state(db: Database, item: dict[str, Any] | None, kind: str, entity_id: str,
                      value: str | None) -> None:
    """Mirror a verified write into the local inventory (membership / name, previous name kept as alias)."""
    with db.tx() as c:
        if kind == "move":
            if value is None or c.execute("SELECT 1 FROM projects WHERE id = ?", (value,)).fetchone():
                c.execute("UPDATE conversations SET current_project_id = ?, membership_known = 1, "
                          "membership_source = 'applied' WHERE id = ?", (value, entity_id))
        else:
            proj = c.execute("SELECT current_name, name_known FROM projects WHERE id = ?", (entity_id,)).fetchone()
            if proj is None or value is None:
                return
            if proj["name_known"] and proj["current_name"] != value:
                c.execute("INSERT OR IGNORE INTO project_aliases (project_id, alias, source, created_at) "
                          "VALUES (?,?,?,?)", (entity_id, proj["current_name"], "previous_name", utcnow()))
            c.execute("UPDATE projects SET current_name = ?, name_known = 1 WHERE id = ?", (value, entity_id))
            c.execute("UPDATE name_proposals SET status = 'applied' WHERE project_id = ? AND status = 'approved' "
                      "AND proposed_name = ?", (entity_id, value))
    if item is not None and (rb := _rollback_of(item)):
        with db.tx() as c:
            c.execute("UPDATE operations SET status = 'rolled_back', rollback_status = 'rolled_back' WHERE id = ?",
                      (rb,))


def _finish_item(db: Database, item: dict[str, Any], status: str, reason: str | None, actor: str, *,
                 operation_id: str | None = None, verified: bool = False) -> None:
    now = utcnow()
    with db.tx() as c:
        c.execute(
            "UPDATE plan_items SET status = ?, status_reason = ?, operation_id = COALESCE(?, operation_id), "
            "verified_at = CASE WHEN ? THEN ? ELSE verified_at END WHERE id = ?",
            (status, reason, operation_id, int(verified or status == VERIFIED), now, item["id"]),
        )
    db.audit(actor, f"plan_item.{status}", "plan_item", item["id"],
             {"plan_id": item["plan_id"], "from": item["status"], "reason": reason, "operation_id": operation_id})


__all__ = [
    "ExecutionRefused",
    "GateStatusFn",
    "WriteOutcome",
    "apply_local_state",
    "apply_plan",
    "get_operation",
    "journal_intent",
    "mark_item",
    "mark_op_succeeded",
    "perform_write",
    "provider_refusals",
    "read_value",
    "required_capabilities",
    "verify_against_snapshot",
]
