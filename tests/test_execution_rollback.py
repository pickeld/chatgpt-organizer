"""execution/rollback.py: automated, conflict and manual rollbacks."""

from __future__ import annotations

import pytest
from _exec_helpers import (
    FIN,
    P3D,
    ManualProvider,
    audit_actions,
    gate_open,
    insert_name_proposal,
    insert_result,
    items,
    make_snapshot,
    provider_from_db,
    set_sharing,
)
from organizer.execution import _provider_protocol as pp
from organizer.execution.executor import (
    ExecutionRefused,
    apply_plan,
    mark_item,
    verify_against_snapshot,
)
from organizer.execution.planner import generate_plan
from organizer.execution.rollback import rollback_operation
from organizer.storage.db import loads


@pytest.fixture
def live(settings):
    settings.organizer.execution.dry_run = False
    return settings


@pytest.fixture
async def applied(seeded_db, live):
    """c-un-1 moved (unassigned -> FIN) through the fake adapter."""
    for p in (FIN, P3D):
        set_sharing(seeded_db, p, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")
    pid = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    prov = provider_from_db(seeded_db)
    rep = await apply_plan(seeded_db, live, pid, prov, actor="x", gate_status_fn=gate_open)
    assert rep["succeeded"] == 1
    op_id = seeded_db.scalar("SELECT id FROM operations")
    return prov, op_id


async def test_automated_rollback_restores_previous_state(seeded_db, live, applied):
    prov, op_id = applied
    out = await rollback_operation(seeded_db, live, op_id, prov, actor="user:dana")
    assert out["status"] == "rolled_back"
    assert prov.conversations["c-un-1"] is None
    assert prov.writes[-1] == ("remove_from_project", ("c-un-1",))
    assert out["operation"]["status"] == "rolled_back" and out["operation"]["rollback_status"] == "rolled_back"
    rb = out["rollback_operation"]
    assert rb["operation_type"] == "rollback" and rb["rollback_of"] == op_id and rb["status"] == "succeeded"
    assert rb["previous_state"] == {"project_id": FIN} and rb["new_state"] == {"project_id": None}
    assert seeded_db.scalar("SELECT current_project_id FROM conversations WHERE id = 'c-un-1'") is None
    acts = audit_actions(seeded_db)
    assert acts.index("operation.intent", acts.index("plan.apply_finished")) < acts.index("operation.rolled_back")
    # a rolled back operation cannot be rolled back again, and re-planning does not re-apply it
    with pytest.raises(ExecutionRefused):
        await rollback_operation(seeded_db, live, op_id, prov, actor="user:dana")
    assert items(seeded_db, generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)) == []


async def test_rollback_conflict_when_user_changed_state(seeded_db, live, applied):
    prov, op_id = applied
    prov.conversations["c-un-1"] = P3D  # intervening user change
    n_writes = len(prov.writes)
    out = await rollback_operation(seeded_db, live, op_id, prov, actor="user:dana")
    assert out["status"] == "conflict"
    assert out["conflict"]["expected_current"] == FIN and out["conflict"]["actual_current"] == P3D
    assert len(prov.writes) == n_writes  # nothing written
    assert out["operation"]["rollback_status"] == "conflict" and out["operation"]["status"] == "succeeded"
    assert "rollback.conflict" in audit_actions(seeded_db)


async def test_rollback_already_in_previous_state(seeded_db, live, applied):
    prov, op_id = applied
    prov.conversations["c-un-1"] = None  # user already undid it
    out = await rollback_operation(seeded_db, live, op_id, prov, actor="x")
    assert out["status"] == "rolled_back" and out["rollback_operation"] is None
    assert prov.writes[-1][0] == "move_conversation"


async def test_rollback_unknown_outcome_then_reconciled(seeded_db, live, applied):
    prov, op_id = applied
    prov.fail["remove_from_project"] = ["apply_then_unknown"]
    out = await rollback_operation(seeded_db, live, op_id, prov, actor="x")
    assert out["status"] == "unknown" and out["operation"]["rollback_status"] == "unknown"
    out2 = await rollback_operation(seeded_db, live, op_id, prov, actor="x")
    assert out2["status"] == "rolled_back"
    assert out2["rollback_operation"]["status"] == "succeeded"
    assert seeded_db.scalar("SELECT COUNT(*) FROM operations WHERE operation_type = 'rollback'") == 1


async def test_rollback_write_failure(seeded_db, live, applied):
    prov, op_id = applied
    prov.fail["remove_from_project"] = [pp.ProviderError("500")]
    out = await rollback_operation(seeded_db, live, op_id, prov, actor="x")
    assert out["status"] == "failed" and out["operation"]["rollback_status"] == "failed"
    assert prov.conversations["c-un-1"] == FIN


async def test_rename_rollback(seeded_db, live):
    set_sharing(seeded_db, FIN, "private")
    insert_name_proposal(seeded_db, FIN, "Personal Finance")
    pid = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    prov = provider_from_db(seeded_db)
    await apply_plan(seeded_db, live, pid, prov, actor="x", gate_status_fn=gate_open)
    op_id = seeded_db.scalar("SELECT id FROM operations")
    out = await rollback_operation(seeded_db, live, op_id, prov, actor="x")
    assert out["status"] == "rolled_back" and prov.projects[FIN]["name"] == "Finance"
    assert seeded_db.scalar("SELECT current_name FROM projects WHERE id = ?", (FIN,)) == "Finance"


@pytest.mark.parametrize("change,frag", [
    ("dry_run", "dry_run"),
    ("rollback_disabled", "rollback_enabled is off"),
])
async def test_rollback_refusals(seeded_db, live, applied, change, frag):
    prov, op_id = applied
    if change == "dry_run":
        live.organizer.execution.dry_run = True
    else:
        live.organizer.execution.rollback_enabled = False
    with pytest.raises(ExecutionRefused) as ei:
        await rollback_operation(seeded_db, live, op_id, prov, actor="x")
    assert any(frag in r for r in ei.value.reasons)
    assert "rollback.refused" in audit_actions(seeded_db)


async def test_rollback_only_succeeded_operations(seeded_db, live, applied):
    prov, op_id = applied
    with seeded_db.tx() as c:
        c.execute("UPDATE operations SET status = 'failed' WHERE id = ?", (op_id,))
    with pytest.raises(ExecutionRefused) as ei:
        await rollback_operation(seeded_db, live, op_id, prov, actor="x")
    assert "only succeeded operations" in ei.value.reasons[0]
    with pytest.raises(LookupError):
        await rollback_operation(seeded_db, live, "op_missing", prov, actor="x")


async def test_manual_rollback_instruction_and_verification(seeded_db, settings):
    set_sharing(seeded_db, FIN, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    [it] = items(seeded_db, pid)
    mark_item(seeded_db, pid, it["id"], "marked_applied", actor="user:dana")
    verify_against_snapshot(seeded_db, make_snapshot(seeded_db, {"c-un-1": FIN}, created_at="2026-02-01T00:00:00Z"))
    with seeded_db.tx() as c:  # what the importer does with that snapshot
        c.execute("UPDATE conversations SET current_project_id = ? WHERE id = 'c-un-1'", (FIN,))
    op_id = seeded_db.scalar("SELECT id FROM operations")

    manual = ManualProvider(conversations={}, projects={}, name="manual")
    out = await rollback_operation(seeded_db, settings, op_id, manual, actor="user:dana")
    assert out["status"] == "manual_pending" and out["operation"]["rollback_status"] == "manual_pending"
    ins = out["instruction"]
    assert ins["deep_link"] == "https://chatgpt.com/c/c-un-1"
    assert "remove it from the project" in ins["text"] and "Finance" in ins["text"]
    assert ins["from_value"] == FIN and ins["to_value"] is None
    plan = seeded_db.one("SELECT * FROM plans WHERE id = ?", (ins["plan_id"],))
    assert plan["kind"] == "rollback" and plan["status"] == "ready"
    [rb_item] = items(seeded_db, ins["plan_id"])
    assert loads(rb_item["evidence"]) == [{"rollback_of": op_id}]
    assert manual.writes == []

    # a new organize plan does not supersede the rollback plan, nor re-propose the original move
    p2 = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    assert items(seeded_db, p2) == []
    assert seeded_db.scalar("SELECT status FROM plans WHERE id = ?", (ins["plan_id"],)) == "ready"

    # the user undoes it by hand; the next import verifies the rollback item
    mark_item(seeded_db, ins["plan_id"], rb_item["id"], "marked_applied", actor="user:dana")
    rep = verify_against_snapshot(seeded_db, make_snapshot(seeded_db, {"c-un-1": None},
                                                           created_at="2026-03-01T00:00:00Z"))
    assert rep["verified"] == 1
    orig = seeded_db.one("SELECT * FROM operations WHERE id = ?", (op_id,))
    assert orig["status"] == "rolled_back" and orig["rollback_status"] == "rolled_back"
    rb_op = seeded_db.one("SELECT * FROM operations WHERE rollback_of = ?", (op_id,))
    assert rb_op["operation_type"] == "rollback" and rb_op["adapter"] == "manual"
    # a second rollback request is refused
    with pytest.raises(ExecutionRefused):
        await rollback_operation(seeded_db, settings, op_id, manual, actor="user:dana")


async def test_manual_rollback_conflict_uses_local_state(seeded_db, settings):
    set_sharing(seeded_db, FIN, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    [it] = items(seeded_db, pid)
    mark_item(seeded_db, pid, it["id"], "marked_applied", actor="user:dana")
    verify_against_snapshot(seeded_db, make_snapshot(seeded_db, {"c-un-1": FIN}))
    with seeded_db.tx() as c:  # later import: the user moved it to 3D Printer meanwhile
        c.execute("UPDATE conversations SET current_project_id = ? WHERE id = 'c-un-1'", (P3D,))
    op_id = seeded_db.scalar("SELECT id FROM operations")
    out = await rollback_operation(seeded_db, settings, op_id, None, actor="user:dana")
    assert out["status"] == "conflict" and out["conflict"]["actual_current"] == P3D
    assert seeded_db.scalar("SELECT COUNT(*) FROM plans WHERE kind = 'rollback'") == 0
