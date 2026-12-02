"""Regression tests for the execution review findings (#4, #5, #8, #9, #10, #11, #12, #13, #19, #24 and the
execution-lens LOW items)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from _exec_helpers import (
    FIN,
    HOME,
    P3D,
    PRX,
    ManualProvider,
    audit_actions,
    gate_closed,
    gate_open,
    insert_name_proposal,
    insert_result,
    insert_review,
    items,
    make_snapshot,
    provider_from_db,
    set_sharing,
)
from organizer.execution import _provider_protocol as pp
from organizer.execution.executor import (
    ExecutionRefused,
    apply_plan,
    destination_blocker,
    mark_item,
    verify_against_snapshot,
)
from organizer.execution.planner import generate_plan
from organizer.execution.policy_engine import eligible
from organizer.execution.rollback import rollback_operation
from organizer.models import ClassificationResult, PolicyState, VerificationStatus
from organizer.storage.db import loads


@pytest.fixture
def live(settings):
    settings.organizer.execution.dry_run = False
    return settings


@pytest.fixture
def plan(seeded_db, live):
    for p in (FIN, P3D, PRX):
        set_sharing(seeded_db, p, "private")
    rids = {
        "c-un-1": insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE", confidence=0.99),
        "c-un-2": insert_result(seeded_db, "c-un-2", P3D, "AUTO_MOVE", confidence=0.97),
        "c-un-3": insert_result(seeded_db, "c-un-3", PRX, "AUTO_MOVE", confidence=0.95),
    }
    pid = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    return SimpleNamespace(id=pid, rids=rids)


def _status(db, pid):
    return {i["entity_id"]: i["status"] for i in items(db, pid)}


def _summary(db, pid):
    return loads(db.scalar("SELECT summary FROM plans WHERE id = ?", (pid,)))


def _writes_for(prov, cid):
    return [w for w in prov.writes if w[1][0] == cid]


# --------------------------------------------------------------------------- #13 planner and the release gate


def test_planner_skips_auto_moves_while_gate_closed(seeded_db, settings):
    set_sharing(seeded_db, FIN, "private")
    set_sharing(seeded_db, P3D, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")
    rid2 = insert_result(seeded_db, "c-un-2", P3D, "REVIEW", confidence=0.8)
    insert_review(seeded_db, "c-un-2", rid2, "accept")
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_closed)
    [it] = items(seeded_db, pid)
    assert it["entity_id"] == "c-un-2" and it["reason"] == "human-reviewed"
    s = _summary(seeded_db, pid)
    assert s["skipped"] == {"gate_closed": 1} and s["release_gate_open"] is False


def test_planner_gate_check_fails_closed(seeded_db, settings):
    set_sharing(seeded_db, FIN, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")

    def broken(db, s):
        raise RuntimeError("boom")

    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=broken)
    assert items(seeded_db, pid) == [] and _summary(seeded_db, pid)["skipped"] == {"gate_closed": 1}


# --------------------------------------------------------------------------- #8 live membership in the planner


def test_planner_does_not_move_a_chat_filed_by_hand(seeded_db, settings):
    set_sharing(seeded_db, FIN, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE", current=None)  # classified while unassigned
    with seeded_db.tx() as c:  # the user filed it in HOME by hand; the next import saw that
        c.execute("UPDATE conversations SET current_project_id = ?, membership_known = 1 WHERE id = 'c-un-1'",
                  (HOME,))
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    assert items(seeded_db, pid) == []
    assert _summary(seeded_db, pid)["skipped"] == {"in_another_project": 1}


def test_planner_skips_result_from_a_replaced_calibrator(seeded_db, settings):
    set_sharing(seeded_db, FIN, "private")
    rid = insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")
    with seeded_db.tx() as c:
        c.execute("UPDATE classification_results SET calibrator_id = 'cal-old' WHERE id = ?", (rid,))
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    assert items(seeded_db, pid) == [] and _summary(seeded_db, pid)["skipped"] == {"calibrator_changed": 1}


# --------------------------------------------------------------------------- #10 missing in source / NotFound


def test_planner_skips_conversations_missing_in_source(seeded_db, settings):
    set_sharing(seeded_db, FIN, "private")
    set_sharing(seeded_db, P3D, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")
    rid2 = insert_result(seeded_db, "c-un-2", P3D, "REVIEW", confidence=0.8)
    insert_review(seeded_db, "c-un-2", rid2, "accept")
    with seeded_db.tx() as c:
        c.execute("UPDATE conversations SET missing_in_source = 1 WHERE id IN ('c-un-1', 'c-un-2')")
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    assert items(seeded_db, pid) == [] and _summary(seeded_db, pid)["skipped"] == {"missing_in_source": 2}


async def test_not_found_on_fresh_read_is_stale_and_batch_continues(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"get_conversation": [pp.NotFound("404")]})
    rep = await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    assert not rep["stopped"] and rep["stale"] == 1 and rep["succeeded"] == 2
    assert _status(seeded_db, plan.id) == {"c-un-1": "stale", "c-un-2": "verified", "c-un-3": "verified"}
    assert _writes_for(prov, "c-un-1") == []


async def test_not_found_destination_is_stale(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"get_project": [pp.NotFound("404")]})
    rep = await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    assert rep["stale"] == 1 and rep["succeeded"] == 2 and not rep["stopped"]


# --------------------------------------------------------------------------- #4 policy re-check before each write


async def test_apply_honours_a_later_human_no_match(seeded_db, live, plan):
    insert_review(seeded_db, "c-un-1", plan.rids["c-un-1"], "no_match")
    prov = provider_from_db(seeded_db)
    rep = await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    it = next(i for i in items(seeded_db, plan.id) if i["entity_id"] == "c-un-1")
    assert it["status"] == "stale" and "no_match" in it["status_reason"]
    assert _writes_for(prov, "c-un-1") == [] and rep["succeeded"] == 2


async def test_apply_honours_a_later_human_choice_of_another_target(seeded_db, live, plan):
    insert_review(seeded_db, "c-un-1", plan.rids["c-un-1"], "choose", PRX)
    prov = provider_from_db(seeded_db)
    await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    assert _status(seeded_db, plan.id)["c-un-1"] == "stale" and _writes_for(prov, "c-un-1") == []


async def test_apply_uses_current_thresholds(seeded_db, live, plan):
    live.organizer.classification.auto_move_threshold = 0.98  # c-un-1 at 0.99 still passes, the others not
    prov = provider_from_db(seeded_db)
    rep = await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    assert _status(seeded_db, plan.id) == {"c-un-1": "verified", "c-un-2": "stale", "c-un-3": "stale"}
    it = next(i for i in items(seeded_db, plan.id) if i["entity_id"] == "c-un-2")
    assert "no longer passes the policy" in it["status_reason"]
    assert rep["succeeded"] == 1 and _writes_for(prov, "c-un-2") == []


async def test_apply_refuses_result_from_a_replaced_calibrator(seeded_db, live, plan):
    with seeded_db.tx() as c:
        c.execute("UPDATE classification_results SET calibrator_id = 'cal-old' WHERE id = ?", (plan.rids["c-un-1"],))
    prov = provider_from_db(seeded_db)
    await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    it = next(i for i in items(seeded_db, plan.id) if i["entity_id"] == "c-un-1")
    assert it["status"] == "stale" and "calibrator_changed" in it["status_reason"]


async def test_apply_refuses_when_reclassified_to_another_target(seeded_db, live, plan):
    insert_result(seeded_db, "c-un-1", PRX, "AUTO_MOVE", confidence=0.99)
    prov = provider_from_db(seeded_db)
    await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    assert _status(seeded_db, plan.id)["c-un-1"] == "stale" and _writes_for(prov, "c-un-1") == []


async def test_apply_revalidates_human_reviewed_items(seeded_db, live):
    set_sharing(seeded_db, FIN, "private")
    rid = insert_result(seeded_db, "c-un-1", FIN, "REVIEW", confidence=0.8)
    insert_review(seeded_db, "c-un-1", rid, "accept", created_at="2026-01-01T00:00:00Z")
    pid = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    [it] = items(seeded_db, pid)
    assert it["reason"] == "human-reviewed"
    insert_review(seeded_db, "c-un-1", rid, "no_match", created_at="2026-01-02T00:00:00Z")  # changed their mind
    prov = provider_from_db(seeded_db)
    await apply_plan(seeded_db, live, pid, prov, actor="x", gate_status_fn=gate_open)
    assert _status(seeded_db, pid) == {"c-un-1": "stale"} and prov.writes == []


# --------------------------------------------------------------------------- #9 sharing fallback


async def test_web_adapter_unknown_sharing_falls_back_to_local_private(seeded_db, live, plan):
    prov = provider_from_db(seeded_db)
    for p in prov.projects.values():  # what WebSessionProvider reports: it cannot see sharing
        p["sharing_status"] = "unknown"
    rep = await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    assert rep["succeeded"] == 3 and rep["failed"] == 0


@pytest.mark.parametrize("reported,local,expect", [
    ("unknown", "private", None),
    (None, "private", None),
    ("private", "unknown", None),
    ("shared", "private", "shared"),
    ("private", "shared", "shared"),
    ("unknown", "unknown", "unknown"),
    (None, "unknown", "unknown"),
])
async def test_destination_sharing_sources(seeded_db, reported, local, expect):
    with seeded_db.tx() as c:
        c.execute("UPDATE projects SET sharing_status = ? WHERE id = ?", (local, FIN))
    proj = {"name": "Finance"} if reported is None else {"name": "Finance", "sharing_status": reported}
    prov = SimpleNamespace(get_project=lambda pid: proj)
    out = await destination_blocker(seeded_db, prov, kind="move", project_id=FIN)
    if expect is None:
        assert out is None
    else:
        assert out is not None and out[0] == "failed" and expect in out[1]


async def test_human_reviewed_move_into_unknown_sharing_is_not_executed(seeded_db, live):
    """REVIEW (not BLOCKED) for unknown sharing is deliberate; execution still fails closed."""
    rid = insert_result(seeded_db, "c-un-1", FIN, "REVIEW", confidence=0.8)  # FIN sharing: unknown (seed default)
    insert_review(seeded_db, "c-un-1", rid, "accept")
    pid = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    assert [i["entity_id"] for i in items(seeded_db, pid)] == ["c-un-1"]  # on the manual checklist
    prov = provider_from_db(seeded_db)
    rep = await apply_plan(seeded_db, live, pid, prov, actor="x", gate_status_fn=gate_open)
    assert rep["failed"] == 1 and prov.writes == []
    assert "sharing status unknown" in items(seeded_db, pid)[0]["status_reason"]


# --------------------------------------------------------------------------- LOW: already-in-target mirrors state


async def test_already_in_target_updates_local_membership(seeded_db, live, plan):
    prov = provider_from_db(seeded_db)
    prov.conversations["c-un-1"] = FIN  # the user did it by hand before the apply
    await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    assert _status(seeded_db, plan.id)["c-un-1"] == "verified"
    row = seeded_db.one("SELECT current_project_id, membership_known FROM conversations WHERE id = 'c-un-1'")
    assert row["current_project_id"] == FIN and row["membership_known"] == 1


# --------------------------------------------------------------------------- #11 unknown outcomes are not stranded


async def test_unknown_item_is_carried_into_the_next_plan_and_reconciled(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": ["apply_then_unknown"]})
    rep = await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    assert rep["unknown"] == 1 and _status(seeded_db, plan.id)["c-un-1"] == "unknown"
    old_item = next(i for i in items(seeded_db, plan.id) if i["entity_id"] == "c-un-1")

    p2 = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    new = {i["entity_id"]: i for i in items(seeded_db, p2)}
    assert new["c-un-1"]["status"] == "unknown" and new["c-un-1"]["seq"] == 1
    assert new["c-un-1"]["idempotency_key"] == old_item["idempotency_key"]
    assert _summary(seeded_db, p2)["carried_over"] == 1
    assert _status(seeded_db, plan.id)["c-un-1"] == "superseded"

    n_writes = len(_writes_for(prov, "c-un-1"))
    rep2 = await apply_plan(seeded_db, live, p2, prov, actor="x", gate_status_fn=gate_open)
    assert _status(seeded_db, p2)["c-un-1"] == "verified" and rep2["succeeded"] == 3
    assert len(_writes_for(prov, "c-un-1")) == n_writes  # reconciled, not re-written
    op = seeded_db.one("SELECT * FROM operations WHERE idempotency_key = ?", (old_item["idempotency_key"],))
    assert op["status"] == "succeeded"


async def test_unknown_item_not_applied_is_retried_after_carry_over(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": [pp.UnknownOutcome("timeout before send")]})
    await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    p2 = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    await apply_plan(seeded_db, live, p2, prov, actor="x", gate_status_fn=gate_open)
    assert _status(seeded_db, p2)["c-un-1"] == "verified" and prov.conversations["c-un-1"] == FIN
    assert seeded_db.scalar("SELECT COUNT(*) FROM operations WHERE entity_id = 'c-un-1'") == 1


async def test_snapshot_reconciles_unknown_operation_of_a_superseded_plan(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": ["apply_then_unknown"]})
    await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    p2 = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    rep = verify_against_snapshot(seeded_db, make_snapshot(seeded_db, {"c-un-1": FIN}))
    assert rep["reconciled"] == 1
    op = seeded_db.one("SELECT * FROM operations WHERE entity_id = 'c-un-1'")
    assert op["status"] == "succeeded" and op["rollback_status"] == "possible"
    assert _status(seeded_db, p2)["c-un-1"] == "verified"
    assert "operation.reconciled" in audit_actions(seeded_db)


async def test_snapshot_showing_previous_state_leaves_unknown_for_apply(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": [pp.UnknownOutcome("timeout")]})
    await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    rep = verify_against_snapshot(seeded_db, make_snapshot(seeded_db, {"c-un-1": None}))
    assert rep["reconciled"] == 0
    assert seeded_db.scalar("SELECT status FROM operations WHERE entity_id = 'c-un-1'") == "unknown"


# --------------------------------------------------------------------------- #12 plans stuck in 'applying'


def _crash_mid_apply(db, pid):
    """What a killed process leaves behind: plan 'applying', the item still pending, the op in flight."""
    with db.tx() as c:
        c.execute("UPDATE plans SET status = 'applying', claimed_at = '2000-01-01T00:00:00Z' WHERE id = ?", (pid,))
        c.execute("UPDATE plan_items SET status = 'pending' WHERE plan_id = ? AND status = 'unknown'", (pid,))
        c.execute("UPDATE operations SET status = 'applying'")


async def test_plan_left_applying_by_a_dead_process_can_be_resumed(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": ["apply_then_unknown"]})
    await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    _crash_mid_apply(seeded_db, plan.id)
    n_writes = len(prov.writes)
    rep = await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    assert rep["plan_status"] == "applied" and set(_status(seeded_db, plan.id).values()) == {"verified"}
    assert len(prov.writes) == n_writes + 2  # c-un-1 reconciled, not re-written
    assert "plan.claim_taken_over" in audit_actions(seeded_db)


async def test_live_claim_is_not_taken_over(seeded_db, live, plan):
    with seeded_db.tx() as c:
        c.execute("UPDATE plans SET status = 'applying', claimed_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') "
                  "WHERE id = ?", (plan.id,))
    with pytest.raises(ExecutionRefused) as ei:
        await apply_plan(seeded_db, live, plan.id, provider_from_db(seeded_db), actor="x", gate_status_fn=gate_open)
    assert "expected 'ready'" in ei.value.reasons[0]


async def test_new_plan_supersedes_a_dead_apply_and_carries_its_in_flight_item(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": ["apply_then_unknown"]})
    await apply_plan(seeded_db, live, plan.id, prov, actor="x", gate_status_fn=gate_open)
    _crash_mid_apply(seeded_db, plan.id)
    p2 = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    assert seeded_db.scalar("SELECT status FROM plans WHERE id = ?", (plan.id,)) == "superseded"
    new = {i["entity_id"]: i["status"] for i in items(seeded_db, p2)}
    assert new == {"c-un-1": "unknown", "c-un-2": "pending", "c-un-3": "pending"}


async def test_apply_records_and_renews_its_claim(seeded_db, live, plan):
    await apply_plan(seeded_db, live, plan.id, provider_from_db(seeded_db), actor="x", gate_status_fn=gate_open)
    assert seeded_db.scalar("SELECT claimed_at FROM plans WHERE id = ?", (plan.id,)) is not None


# --------------------------------------------------------------------------- #5 rollback destination checks


async def _applied_rename(seeded_db, live):
    set_sharing(seeded_db, FIN, "private")
    insert_name_proposal(seeded_db, FIN, "Personal Finance")
    pid = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    prov = provider_from_db(seeded_db)
    rep = await apply_plan(seeded_db, live, pid, prov, actor="x", gate_status_fn=gate_open)
    assert rep["succeeded"] == 1
    return prov, seeded_db.scalar("SELECT id FROM operations")


async def test_automated_rollback_never_renames_a_shared_project(seeded_db, live):
    prov, op_id = await _applied_rename(seeded_db, live)
    prov.projects[FIN]["sharing_status"] = "shared"
    set_sharing(seeded_db, FIN, "shared")
    n = len(prov.writes)
    with pytest.raises(ExecutionRefused) as ei:
        await rollback_operation(seeded_db, live, op_id, prov, actor="mcp")
    assert "shared" in ei.value.reasons[0] and len(prov.writes) == n
    assert seeded_db.scalar("SELECT status FROM operations WHERE id = ?", (op_id,)) == "succeeded"
    assert seeded_db.scalar("SELECT COUNT(*) FROM operations WHERE operation_type = 'rollback'") == 0


async def test_automated_rollback_refuses_a_name_collision(seeded_db, live):
    prov, op_id = await _applied_rename(seeded_db, live)
    with seeded_db.tx() as c:
        c.execute("UPDATE projects SET current_name = 'Finance' WHERE id = ?", (PRX,))
    with pytest.raises(ExecutionRefused) as ei:
        await rollback_operation(seeded_db, live, op_id, prov, actor="mcp")
    assert "collides" in ei.value.reasons[0] and prov.projects[FIN]["name"] == "Personal Finance"


async def test_automated_rollback_never_moves_back_into_a_shared_project(seeded_db, live):
    for p in (FIN, P3D):
        set_sharing(seeded_db, p, "private")
    rid = insert_result(seeded_db, "c-3d-1", FIN, "REVIEW", confidence=0.8)
    insert_review(seeded_db, "c-3d-1", rid, "choose", FIN)
    pid = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    prov = provider_from_db(seeded_db)
    assert (await apply_plan(seeded_db, live, pid, prov, actor="x", gate_status_fn=gate_open))["succeeded"] == 1
    op_id = seeded_db.scalar("SELECT id FROM operations")
    prov.projects[P3D]["sharing_status"] = "shared"  # the original project was shared meanwhile
    n = len(prov.writes)
    with pytest.raises(ExecutionRefused):
        await rollback_operation(seeded_db, live, op_id, prov, actor="x")
    assert len(prov.writes) == n and prov.conversations["c-3d-1"] == FIN


# --------------------------------------------------------------------------- LOW: skipped manual rollback


async def test_skipped_manual_rollback_can_be_requested_again(seeded_db, settings):
    set_sharing(seeded_db, FIN, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    [it] = items(seeded_db, pid)
    mark_item(seeded_db, pid, it["id"], "marked_applied", actor="user:dana")
    verify_against_snapshot(seeded_db, make_snapshot(seeded_db, {"c-un-1": FIN}))
    with seeded_db.tx() as c:
        c.execute("UPDATE conversations SET current_project_id = ? WHERE id = 'c-un-1'", (FIN,))
    op_id = seeded_db.scalar("SELECT id FROM operations")
    manual = ManualProvider(conversations={}, projects={}, name="manual")

    first = await rollback_operation(seeded_db, settings, op_id, manual, actor="user:dana")
    assert first["status"] == "manual_pending"
    with pytest.raises(ExecutionRefused):  # an open manual rollback blocks a second one
        await rollback_operation(seeded_db, settings, op_id, manual, actor="user:dana")
    ins = first["instruction"]
    mark_item(seeded_db, ins["plan_id"], ins["item_id"], "skipped", actor="user:dana")
    again = await rollback_operation(seeded_db, settings, op_id, manual, actor="user:dana")
    assert again["status"] == "manual_pending" and again["instruction"]["plan_id"] != ins["plan_id"]


async def test_automated_rollback_item_already_restored_marks_original_rolled_back(seeded_db, live):
    """A rollback item applied through apply_plan when the state is already restored (executor step 4)."""
    for p in (FIN,):
        set_sharing(seeded_db, p, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")
    pid = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    [it] = items(seeded_db, pid)
    mark_item(seeded_db, pid, it["id"], "marked_applied", actor="user:dana")
    verify_against_snapshot(seeded_db, make_snapshot(seeded_db, {"c-un-1": FIN}))
    with seeded_db.tx() as c:
        c.execute("UPDATE conversations SET current_project_id = ? WHERE id = 'c-un-1'", (FIN,))
    op_id = seeded_db.scalar("SELECT id FROM operations")
    manual = ManualProvider(conversations={}, projects={}, name="manual")
    ins = (await rollback_operation(seeded_db, live, op_id, manual, actor="user:dana"))["instruction"]
    prov = provider_from_db(seeded_db)
    prov.conversations["c-un-1"] = None  # already undone by hand
    await apply_plan(seeded_db, live, ins["plan_id"], prov, actor="x", gate_status_fn=gate_open)
    orig = seeded_db.one("SELECT status, rollback_status FROM operations WHERE id = ?", (op_id,))
    assert orig["status"] == "rolled_back" and orig["rollback_status"] == "rolled_back"
    assert seeded_db.scalar("SELECT current_project_id FROM conversations WHERE id = 'c-un-1'") is None


# --------------------------------------------------------------------------- #24 runner-up probability


def test_runner_up_probability_is_bounded_by_the_leaders_complement():
    from organizer.classification.results import runner_up_probability

    assert runner_up_probability(0.97, 0.97) == pytest.approx(0.03)
    assert runner_up_probability(0.6, 0.1) == pytest.approx(0.1)
    assert runner_up_probability(0.5, None) is None
    assert runner_up_probability(1.0, 1.0) == 0.0


def test_isotonic_plateau_no_longer_zeroes_the_margin(settings):
    from organizer.classification.pipeline import _calibrate

    plateau = SimpleNamespace(id="cal-iso", predict=lambda x: 1.0 if x >= 0.55 else 0.2)
    env = SimpleNamespace(gate_open=True, calibrator=plateau)
    conf, runner, cal_id = _calibrate(env, 0.85, 0.6)  # both raw scores sit on the same isotonic block
    assert (conf, runner, cal_id) == (1.0, 0.0, "cal-iso")
    result = ClassificationResult(conversation_id="c", current_project_id=None, target_project_id=FIN, raw_score=0.85,
                                  calibrated_confidence=conf, runner_up_confidence=runner,
                                  verification_status=VerificationStatus.PASS, content_hash="h")
    state = PolicyState(target_exists=True, target_shared=False, permissions_verified=True, privacy_verified=True,
                        source_unchanged=True, already_applied=False)
    assert eligible(result, state, settings.organizer.classification)
    # without a calibrator the margin stays on raw scores
    assert _calibrate(SimpleNamespace(gate_open=False, calibrator=None), 0.85, 0.6) == (None, 0.6, None)


def test_evaluation_uses_the_same_runner_up_basis():
    from organizer.classification.results import runner_up_probability
    from organizer.evaluation.runner import Labelled, _items
    from organizer.models import Candidate

    res = ClassificationResult(
        conversation_id="c", current_project_id=None, target_project_id=FIN, raw_score=0.85,
        calibrated_confidence=None, runner_up_project_id=P3D,
        candidates=[Candidate(project_id=FIN, combined_score=0.85), Candidate(project_id=P3D, combined_score=0.6)],
        verification_status=VerificationStatus.PASS, content_hash="h")
    plateau = SimpleNamespace(predict=lambda x: 0.95 if x >= 0.55 else 0.2)
    [item] = _items([Labelled("c", FIN, "review", "c", res, "en")], plateau)
    assert item.confidence == 0.95
    assert item.runner_up_confidence == pytest.approx(runner_up_probability(0.95, 0.95))
