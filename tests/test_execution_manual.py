"""Manual write path: mark items, verify against the next snapshot (postcondition)."""

from __future__ import annotations

import pytest
from _exec_helpers import (
    FIN,
    P3D,
    PRX,
    audit_actions,
    gate_open,
    insert_name_proposal,
    insert_result,
    items,
    make_snapshot,
    set_sharing,
)
from organizer.execution.executor import mark_item, verify_against_snapshot
from organizer.execution.planner import generate_plan
from organizer.storage.db import loads


@pytest.fixture
def plan(seeded_db, settings):
    for p in (FIN, P3D, PRX):
        set_sharing(seeded_db, p, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE", confidence=0.99)
    insert_result(seeded_db, "c-un-2", P3D, "AUTO_MOVE", confidence=0.97)
    insert_result(seeded_db, "c-un-3", PRX, "AUTO_MOVE", confidence=0.95)
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    return pid, {i["entity_id"]: i for i in items(seeded_db, pid)}


def test_mark_item_transitions_and_audit(seeded_db, plan):
    pid, its = plan
    iid = its["c-un-1"]["id"]
    out = mark_item(seeded_db, pid, iid, "marked_applied", actor="user:dana")
    assert out["status"] == "marked_applied" and out["marked_at"]
    out = mark_item(seeded_db, pid, iid, "pending", actor="user:dana")
    assert out["status"] == "pending" and out["marked_at"] is None
    out = mark_item(seeded_db, pid, iid, "skipped", actor="user:dana")
    assert out["status"] == "skipped"
    rows = seeded_db.query("SELECT actor, details FROM audit_log WHERE action = 'plan_item.marked'")
    assert len(rows) == 3 and {r["actor"] for r in rows} == {"user:dana"}
    assert loads(rows[0]["details"])["to"] == "marked_applied"


@pytest.mark.parametrize("bad", ["verified", "failed", "applied", ""])
def test_mark_item_never_sets_verified(seeded_db, plan, bad):
    pid, its = plan
    with pytest.raises(ValueError):
        mark_item(seeded_db, pid, its["c-un-1"]["id"], bad, actor="user:x")


def test_mark_item_wrong_plan(seeded_db, plan):
    _, its = plan
    with pytest.raises(LookupError):
        mark_item(seeded_db, "plan_nope", its["c-un-1"]["id"], "skipped", actor="user:x")


def test_verify_against_snapshot(seeded_db, plan):
    pid, its = plan
    mark_item(seeded_db, pid, its["c-un-1"]["id"], "marked_applied", actor="user:dana")  # done correctly
    mark_item(seeded_db, pid, its["c-un-2"]["id"], "marked_applied", actor="user:dana")  # moved to wrong project
    # c-un-3 stays pending and the snapshot does not know its membership
    snap = make_snapshot(seeded_db, {"c-un-1": FIN, "c-un-2": PRX}, unknown=("c-un-3",))
    rep = verify_against_snapshot(seeded_db, snap, actor="system")
    assert rep["verified"] == 1 and rep["failed"] == 1 and rep["unknown"] == 1
    by = {i["entity_id"]: i for i in items(seeded_db, pid)}
    assert by["c-un-1"]["status"] == "verified" and by["c-un-1"]["verified_at"]
    assert by["c-un-2"]["status"] == "failed" and PRX in by["c-un-2"]["status_reason"]
    assert by["c-un-3"]["status"] == "pending"

    op = seeded_db.one("SELECT * FROM operations WHERE id = ?", (by["c-un-1"]["operation_id"],))
    assert op["adapter"] == "manual" and op["status"] == "succeeded" and op["verified_at"]
    assert op["operation_type"] == "move_conversation" and op["idempotency_key"] == by["c-un-1"]["idempotency_key"]
    assert loads(op["previous_state"]) == {"project_id": None} and loads(op["new_state"]) == {"project_id": FIN}
    assert seeded_db.scalar("SELECT COUNT(*) FROM operations") == 1  # failed items create no operation
    acts = audit_actions(seeded_db)
    assert "plan_item.verified" in acts and "plan_item.failed" in acts and "plan.verified_against_snapshot" in acts


def test_unknown_membership_keeps_marked_item(seeded_db, plan):
    pid, its = plan
    mark_item(seeded_db, pid, its["c-un-1"]["id"], "marked_applied", actor="user:dana")
    snap = make_snapshot(seeded_db, {}, unknown=("c-un-1",))
    rep = verify_against_snapshot(seeded_db, snap)
    assert rep["verified"] == 0 and rep["failed"] == 0
    assert seeded_db.scalar("SELECT status FROM plan_items WHERE id = ?", (its["c-un-1"]["id"],)) == "marked_applied"


def test_pending_item_done_without_marking_is_verified_and_mismatch_stays_pending(seeded_db, plan):
    pid, _ = plan
    snap = make_snapshot(seeded_db, {"c-un-1": FIN, "c-un-2": None})
    rep = verify_against_snapshot(seeded_db, snap)
    assert rep["verified"] == 1 and rep["unchanged"] == 1 and rep["failed"] == 0
    st = {i["entity_id"]: i["status"] for i in items(seeded_db, pid)}
    assert st == {"c-un-1": "verified", "c-un-2": "pending", "c-un-3": "pending"}


def test_all_verified_marks_plan_applied_and_is_idempotent(seeded_db, plan):
    pid, its = plan
    for i in its.values():
        mark_item(seeded_db, pid, i["id"], "marked_applied", actor="user:dana")
    snap = make_snapshot(seeded_db, {"c-un-1": FIN, "c-un-2": P3D, "c-un-3": PRX})
    verify_against_snapshot(seeded_db, snap)
    assert seeded_db.scalar("SELECT status FROM plans WHERE id = ?", (pid,)) == "applied"
    # verified items are final: re-verification and re-marking do nothing / refuse
    assert verify_against_snapshot(seeded_db, snap)["checked"] == 0
    with pytest.raises(ValueError):
        mark_item(seeded_db, pid, its["c-un-1"]["id"], "pending", actor="user:dana")
    assert seeded_db.scalar("SELECT COUNT(*) FROM operations") == 3


def test_partial_verification_marks_plan_partially_applied(seeded_db, plan):
    pid, its = plan
    mark_item(seeded_db, pid, its["c-un-1"]["id"], "marked_applied", actor="user:dana")
    verify_against_snapshot(seeded_db, make_snapshot(seeded_db, {"c-un-1": FIN}))
    assert seeded_db.scalar("SELECT status FROM plans WHERE id = ?", (pid,)) == "partially_applied"


def test_rename_verified_when_name_matches(seeded_db, settings):
    insert_name_proposal(seeded_db, FIN, "Personal Finance & Investments")
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    [it] = items(seeded_db, pid)
    mark_item(seeded_db, pid, it["id"], "marked_applied", actor="user:dana")
    snap = make_snapshot(seeded_db, {})
    assert verify_against_snapshot(seeded_db, snap)["verified"] == 0  # name not yet known to have changed
    with seeded_db.tx() as c:  # the user supplies the new name (metadata import)
        c.execute("UPDATE projects SET current_name = 'Personal Finance & Investments' WHERE id = ?", (FIN,))
    assert verify_against_snapshot(seeded_db, snap)["verified"] == 1
    op = seeded_db.one("SELECT * FROM operations")
    assert op["operation_type"] == "rename_project" and loads(op["new_state"]) == {
        "name": "Personal Finance & Investments"}
    assert seeded_db.scalar("SELECT status FROM name_proposals WHERE project_id = ?", (FIN,)) == "applied"


def test_verify_unknown_snapshot(seeded_db):
    with pytest.raises(LookupError):
        verify_against_snapshot(seeded_db, "snap_missing")
