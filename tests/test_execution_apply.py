"""Automated write path: refusals, journaled intent, verification, stale / unknown handling, idempotency."""

from __future__ import annotations

import pytest
from _exec_helpers import (
    FIN,
    P3D,
    PRX,
    Caps,
    ManualProvider,
    audit_actions,
    gate_closed,
    gate_open,
    insert_name_proposal,
    insert_result,
    items,
    provider_from_db,
    set_sharing,
)
from organizer.execution import _provider_protocol as pp
from organizer.execution.executor import (
    ExecutionRefused,
    apply_plan,
    required_capabilities,
)
from organizer.execution.planner import generate_plan
from organizer.storage.db import loads


@pytest.fixture
def live(settings):
    settings.organizer.execution.dry_run = False
    return settings


@pytest.fixture
def plan(seeded_db, live):
    for p in (FIN, P3D, PRX):
        set_sharing(seeded_db, p, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE", confidence=0.99)
    insert_result(seeded_db, "c-un-2", P3D, "AUTO_MOVE", confidence=0.97)
    insert_result(seeded_db, "c-un-3", PRX, "AUTO_MOVE", confidence=0.95)
    return generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)


def _status(db, pid):
    return {i["entity_id"]: i["status"] for i in items(db, pid)}


# --------------------------------------------------------------------------- refusals


async def test_refused_in_dry_run_with_every_reason(seeded_db, settings, plan):
    settings.organizer.execution.dry_run = True
    prov = ManualProvider(conversations={}, projects={}, name="manual", enabled=False,
                          capabilities=Caps(move_conversation=False))
    with pytest.raises(ExecutionRefused) as ei:
        await apply_plan(seeded_db, settings, plan, prov, actor="user:x", gate_status_fn=gate_closed)
    reasons = " | ".join(ei.value.reasons)
    for frag in ("dry_run", "manual path", "not enabled", "lacks capabilities: move_conversation",
                 "release gate closed: only 0 held-out labels"):
        assert frag in reasons
    assert len(ei.value.reasons) == 5
    assert "plan.apply_refused" in audit_actions(seeded_db)
    assert seeded_db.scalar("SELECT COUNT(*) FROM operations") == 0
    assert seeded_db.scalar("SELECT status FROM plans WHERE id = ?", (plan,)) == "ready"


async def test_refused_with_manual_provider(seeded_db, live, plan):
    prov = ManualProvider(conversations={}, projects={}, name="manual")
    with pytest.raises(ExecutionRefused) as ei:
        await apply_plan(seeded_db, live, plan, prov, actor="user:x", gate_status_fn=gate_open)
    assert ei.value.reasons == ["provider 'manual' is the manual path, not an authorized automated adapter"]


async def test_refused_when_gate_closed(seeded_db, live, plan):
    prov = provider_from_db(seeded_db)
    with pytest.raises(ExecutionRefused) as ei:
        await apply_plan(seeded_db, live, plan, prov, actor="user:x", gate_status_fn=gate_closed)
    assert ei.value.reasons[0].startswith("release gate closed")
    assert prov.writes == []


async def test_default_gate_fails_closed_without_evaluation_module(seeded_db, live, plan):
    with pytest.raises(ExecutionRefused) as ei:
        await apply_plan(seeded_db, live, plan, provider_from_db(seeded_db), actor="user:x")
    assert any("release gate" in r for r in ei.value.reasons)


async def test_gate_function_error_fails_closed(seeded_db, live, plan):
    def boom(db, s):
        raise RuntimeError("db locked")

    with pytest.raises(ExecutionRefused) as ei:
        await apply_plan(seeded_db, live, plan, provider_from_db(seeded_db), actor="x", gate_status_fn=boom)
    assert "release gate check failed: RuntimeError" in ei.value.reasons[0]


async def test_refused_for_disabled_provider_and_missing_plan_status(seeded_db, live, plan):
    with seeded_db.tx() as c:
        c.execute("UPDATE plans SET status = 'superseded' WHERE id = ?", (plan,))
    prov = provider_from_db(seeded_db, enabled=False)
    with pytest.raises(ExecutionRefused) as ei:
        await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert ei.value.reasons == ["provider 'fake-web' is not enabled", "plan status is 'superseded', expected 'ready'"]


async def test_refused_when_auto_move_disabled(seeded_db, live, plan):
    live.organizer.conversations.auto_move = False
    with pytest.raises(ExecutionRefused) as ei:
        await apply_plan(seeded_db, live, plan, provider_from_db(seeded_db), actor="x", gate_status_fn=gate_open)
    assert ei.value.reasons == ["conversations.auto_move is off: auto-move items need the manual checklist"]


async def test_unknown_plan(seeded_db, live):
    with pytest.raises(LookupError):
        await apply_plan(seeded_db, live, "plan_nope", provider_from_db(seeded_db), actor="x",
                         gate_status_fn=gate_open)


def test_required_capabilities():
    its = [{"kind": "move", "to_value": "p"}, {"kind": "move", "to_value": None}, {"kind": "rename", "to_value": "n"}]
    assert required_capabilities(its) == ["move_conversation", "read", "remove_from_project", "rename_project",
                                          "verify"]
    assert required_capabilities([]) == ["read", "verify"]


# --------------------------------------------------------------------------- success


async def test_apply_success_journals_before_write(seeded_db, live, plan):
    prov = provider_from_db(seeded_db)
    rep = await apply_plan(seeded_db, live, plan, prov, actor="user:dana", gate_status_fn=gate_open)
    assert rep["succeeded"] == 3 and rep["failed"] == 0 and not rep["stopped"] and rep["plan_status"] == "applied"
    assert prov.conversations["c-un-1"] == FIN and prov.conversations["c-un-2"] == P3D
    # the provider saw a durable journal row (intent -> applying) before every write
    assert prov.journal_seen == ["applying"] * 3
    assert _status(seeded_db, plan) == {"c-un-1": "verified", "c-un-2": "verified", "c-un-3": "verified"}
    ops = seeded_db.query("SELECT * FROM operations ORDER BY created_at")
    assert len(ops) == 3 and {o["status"] for o in ops} == {"succeeded"}
    assert {o["adapter"] for o in ops} == {"fake-web"} and all(o["verified_at"] for o in ops)
    assert {o["rollback_status"] for o in ops} == {"possible"}
    assert loads(ops[0]["previous_state"]) == {"project_id": None}
    assert seeded_db.scalar("SELECT COUNT(*) FROM operation_attempts WHERE outcome = 'ok'") == 3
    # local inventory mirrors the verified writes
    assert seeded_db.scalar("SELECT current_project_id FROM conversations WHERE id = 'c-un-1'") == FIN
    assert seeded_db.scalar("SELECT membership_source FROM conversations WHERE id = 'c-un-1'") == "applied"
    # audit: intent recorded before applying, success after, every row has the actor
    acts = [a for a in audit_actions(seeded_db) if a.startswith("operation.")]
    assert acts[:3] == ["operation.intent", "operation.applying", "operation.succeeded"]
    assert seeded_db.scalar("SELECT COUNT(*) FROM audit_log WHERE actor != 'user:dana' "
                            "AND action LIKE 'operation.%'") == 0


async def test_rename_through_provider(seeded_db, live):
    set_sharing(seeded_db, FIN, "private")
    insert_name_proposal(seeded_db, FIN, "Personal Finance & Investments")
    pid = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    prov = provider_from_db(seeded_db)
    rep = await apply_plan(seeded_db, live, pid, prov, actor="x", gate_status_fn=gate_open)
    assert rep["succeeded"] == 1
    assert prov.projects[FIN]["name"] == "Personal Finance & Investments"
    assert seeded_db.scalar("SELECT current_name FROM projects WHERE id = ?", (FIN,)) == "Personal Finance & Investments"
    assert seeded_db.scalar("SELECT alias FROM project_aliases WHERE project_id = ?", (FIN,)) == "Finance"
    assert seeded_db.scalar("SELECT status FROM name_proposals WHERE project_id = ?", (FIN,)) == "applied"


async def test_batch_limit_defers_rest(seeded_db, live, plan):
    live.organizer.execution.max_operations_per_batch = 1
    prov = provider_from_db(seeded_db)
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["processed"] == 1 and rep["deferred"] == 2 and rep["plan_status"] == "partially_applied"
    rep2 = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)  # resume
    assert rep2["succeeded"] == 1 and rep2["deferred"] == 1
    assert len(prov.writes) == 2


# --------------------------------------------------------------------------- stale / blocked


async def test_stale_source_is_skipped_without_write(seeded_db, live, plan):
    prov = provider_from_db(seeded_db)
    prov.conversations["c-un-2"] = PRX  # the user moved it elsewhere after classification
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["stale"] == 1 and rep["succeeded"] == 2
    st = items(seeded_db, plan)
    stale = next(i for i in st if i["entity_id"] == "c-un-2")
    assert stale["status"] == "stale" and "found " + PRX in stale["status_reason"]
    assert ("move_conversation", ("c-un-2", P3D)) not in prov.writes


async def test_content_changed_since_classification_is_stale(seeded_db, live, plan):
    with seeded_db.tx() as c:
        c.execute("UPDATE conversations SET content_hash = 'sha256:edited' WHERE id = 'c-un-1'")
    prov = provider_from_db(seeded_db)
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["stale"] == 1
    assert all(w[1][0] != "c-un-1" for w in prov.writes)


async def test_already_in_target_needs_no_write(seeded_db, live, plan):
    prov = provider_from_db(seeded_db)
    prov.conversations["c-un-1"] = FIN
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["already_satisfied"] == 1 and len(prov.writes) == 2


async def test_destination_must_be_private_at_provider(seeded_db, live, plan):
    # locally private, but the provider reports it shared: the provider wins (see test_execution_fixes for the
    # unknown-at-provider fallback and the fail-closed cases)
    frag = "shared"
    prov = provider_from_db(seeded_db)
    prov.projects[FIN]["sharing_status"] = "shared"
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["failed"] == 1
    item = next(i for i in items(seeded_db, plan) if i["entity_id"] == "c-un-1")
    assert item["status"] == "failed" and frag in item["status_reason"]
    assert all(w[1][0] != "c-un-1" for w in prov.writes)


async def test_missing_destination_is_stale(seeded_db, live, plan):
    prov = provider_from_db(seeded_db)
    del prov.projects[FIN]
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["stale"] == 1 and rep["succeeded"] == 2


# --------------------------------------------------------------------------- failures


async def test_unknown_outcome_stops_batch(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": [pp.UnknownOutcome("timeout")]})
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["stopped"] and rep["unknown"] == 1 and rep["processed"] == 1 and rep["deferred"] == 2
    assert _status(seeded_db, plan) == {"c-un-1": "unknown", "c-un-2": "pending", "c-un-3": "pending"}
    op = seeded_db.one("SELECT * FROM operations")
    assert op["status"] == "unknown" and "unknown outcome" in op["error"]
    assert seeded_db.scalar("SELECT outcome FROM operation_attempts") == "unknown"
    assert rep["plan_status"] == "partially_applied"
    # local state is untouched
    assert seeded_db.scalar("SELECT current_project_id FROM conversations WHERE id = 'c-un-1'") is None


async def test_unknown_outcome_then_rerun_reconciles_without_duplicate(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": ["apply_then_unknown"]})
    await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert prov.conversations["c-un-1"] == FIN  # it did happen
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["succeeded"] == 3
    writes_c1 = [w for w in prov.writes if w[1][0] == "c-un-1"]
    assert len(writes_c1) == 1  # reconciled by reading, not re-written
    assert seeded_db.scalar("SELECT COUNT(*) FROM operations") == 3
    op = seeded_db.one("SELECT * FROM operations WHERE entity_id = 'c-un-1'")
    assert op["status"] == "succeeded" and "reconciled" in op["error"]
    assert "operation.reconciled" in audit_actions(seeded_db)


async def test_unknown_outcome_not_applied_retries_same_operation(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": [pp.UnknownOutcome("timeout")]})
    await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["succeeded"] == 3
    op = seeded_db.one("SELECT * FROM operations WHERE entity_id = 'c-un-1'")
    assert op["status"] == "succeeded"
    assert seeded_db.scalar("SELECT COUNT(*) FROM operation_attempts WHERE operation_id = ?", (op["id"],)) == 2
    assert seeded_db.scalar("SELECT COUNT(*) FROM operations") == 3


async def test_provider_claims_success_but_postcondition_fails(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": ["lie"]})
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["stopped"] and rep["unknown"] == 1
    assert seeded_db.scalar("SELECT error FROM operations") == "postcondition not observed after the write"


async def test_continue_after_unknown_when_configured(seeded_db, live, plan):
    live.organizer.execution.stop_on_unexpected_error = False
    prov = provider_from_db(seeded_db, fail={"move_conversation": [pp.UnknownOutcome("timeout")]})
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert not rep["stopped"] and rep["unknown"] == 1 and rep["succeeded"] == 2


async def test_permission_denied_fails_and_stops(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": [pp.PermissionDenied("403")]})
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["stopped"] and rep["failed"] == 1
    assert _status(seeded_db, plan)["c-un-1"] == "failed"
    assert seeded_db.scalar("SELECT status FROM operations") == "failed"


async def test_provider_error_fails_item_and_continues(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": [pp.ProviderError("500")]})
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert not rep["stopped"] and rep["failed"] == 1 and rep["succeeded"] == 2


async def test_stale_state_from_write_marks_item_stale(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": [pp.StaleState("etag")]})
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["stale"] == 1 and _status(seeded_db, plan)["c-un-1"] == "stale"


async def test_rate_limited_defers_and_stops(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"move_conversation": [pp.RateLimited("429")]})
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["stopped"] and _status(seeded_db, plan)["c-un-1"] == "pending"
    rep2 = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep2["succeeded"] == 3 and seeded_db.scalar("SELECT COUNT(*) FROM operations") == 3


async def test_read_failure_before_write_stops_without_write(seeded_db, live, plan):
    prov = provider_from_db(seeded_db, fail={"get_conversation": [pp.ProviderError("boom")]})
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["stopped"] and prov.writes == [] and _status(seeded_db, plan)["c-un-1"] == "pending"


# --------------------------------------------------------------------------- idempotency


async def test_rerun_and_replan_make_zero_duplicate_operations(seeded_db, live, plan):
    prov = provider_from_db(seeded_db)
    await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    with pytest.raises(ExecutionRefused):  # applied plans are not re-run
        await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    p2 = generate_plan(seeded_db, live, actor="system", gate_status_fn=gate_open)
    assert items(seeded_db, p2) == []
    rep = await apply_plan(seeded_db, live, p2, prov, actor="x", gate_status_fn=gate_open)
    assert rep["processed"] == 0
    assert len(prov.writes) == 3 and seeded_db.scalar("SELECT COUNT(*) FROM operations") == 3


async def test_crash_after_success_is_not_reapplied(seeded_db, live, plan):
    prov = provider_from_db(seeded_db)
    await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    # simulate a crash that lost the item update but not the journal
    with seeded_db.tx() as c:
        c.execute("UPDATE plan_items SET status = 'pending' WHERE plan_id = ?", (plan,))
        c.execute("UPDATE plans SET status = 'ready' WHERE id = ?", (plan,))
    rep = await apply_plan(seeded_db, live, plan, prov, actor="x", gate_status_fn=gate_open)
    assert rep["duplicates_skipped"] == 3 and len(prov.writes) == 3
    assert set(_status(seeded_db, plan).values()) == {"verified"}
