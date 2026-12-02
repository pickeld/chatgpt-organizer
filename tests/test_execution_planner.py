"""execution/planner.py: dry-run manifest generation."""

from __future__ import annotations

from _exec_helpers import (
    FIN,
    HOME,
    P3D,
    PRX,
    audit_actions,
    gate_open,
    insert_name_proposal,
    insert_result,
    insert_review,
    items,
    set_sharing,
)
from organizer.execution._common import idempotency_key
from organizer.execution.executor import mark_item
from organizer.execution.planner import generate_plan
from organizer.storage.db import loads


def _plan(db, pid):
    row = db.one("SELECT * FROM plans WHERE id = ?", (pid,))
    return dict(row), loads(row["summary"])


def test_auto_move_becomes_move_item(seeded_db, settings):
    set_sharing(seeded_db, FIN, "private")
    rid = insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE", confidence=0.96)
    pid = generate_plan(seeded_db, settings, actor="user:tester", gate_status_fn=gate_open)
    plan, summary = _plan(seeded_db, pid)
    assert plan["status"] == "ready" and plan["mode"] == "dry_run" and plan["kind"] == "organize"
    [it] = items(seeded_db, pid)
    assert it["kind"] == "move" and it["entity_id"] == "c-un-1"
    assert it["from_value"] is None and it["to_value"] == FIN
    assert it["reason"] == "auto-move" and it["result_id"] == rid and it["status"] == "pending"
    assert it["deep_link"] == "https://chatgpt.com/c/c-un-1"
    h = seeded_db.scalar("SELECT content_hash FROM conversations WHERE id = 'c-un-1'")
    assert it["idempotency_key"] == idempotency_key("move", "c-un-1", None, FIN, h)
    assert summary["items"] == 1 and summary["moves"] == 1 and summary["by_reason"] == {"auto-move": 1}
    assert "plan.generated" in audit_actions(seeded_db)
    assert seeded_db.scalar("SELECT actor FROM audit_log WHERE action = 'plan.generated'") == "user:tester"


def test_auto_move_rechecked_against_current_state(seeded_db, settings):
    # unknown sharing (the seeded default) is never an automatic destination
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")
    # content changed since classification
    set_sharing(seeded_db, P3D, "private")
    insert_result(seeded_db, "c-un-2", P3D, "AUTO_MOVE", content_hash="sha256:old")
    # below threshold although labelled AUTO_MOVE (policy re-check)
    set_sharing(seeded_db, PRX, "private")
    insert_result(seeded_db, "c-un-3", PRX, "AUTO_MOVE", confidence=0.80)
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    assert items(seeded_db, pid) == []
    skipped = _plan(seeded_db, pid)[1]["skipped"]
    assert skipped == {"no_longer_eligible": 1, "shared_or_unknown_sharing_target": 1, "stale_content": 1}


def test_auto_move_skips_unknown_membership(seeded_db, settings):
    set_sharing(seeded_db, FIN, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")
    with seeded_db.tx() as c:
        c.execute("UPDATE conversations SET membership_known = 0 WHERE id = 'c-un-1'")
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    assert items(seeded_db, pid) == [] and _plan(seeded_db, pid)[1]["skipped"] == {"membership_unknown": 1}


def test_review_needs_human_decision(seeded_db, settings):
    set_sharing(seeded_db, FIN, "private")
    r1 = insert_result(seeded_db, "c-un-1", FIN, "REVIEW", confidence=0.8)
    r5 = insert_result(seeded_db, "c-un-5", FIN, "REVIEW", confidence=0.75)
    insert_result(seeded_db, "c-un-3", None, "NO_MATCH", confidence=None)
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    assert items(seeded_db, pid) == []

    insert_review(seeded_db, "c-un-1", r1, "accept")
    insert_review(seeded_db, "c-un-5", r5, "choose", chosen=HOME)  # human picked a different project
    insert_review(seeded_db, "c-un-3", None, "skip")
    pid2 = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    got = {i["entity_id"]: i for i in items(seeded_db, pid2)}
    assert set(got) == {"c-un-1", "c-un-5"}
    assert got["c-un-1"]["to_value"] == FIN and got["c-un-1"]["reason"] == "human-reviewed"
    # human choice may go to a project with unknown sharing (the user applies it by hand)
    assert got["c-un-5"]["to_value"] == HOME
    ev = loads(got["c-un-1"]["evidence"])
    assert ev[0]["action"] == "accept" and ev[0]["reviewer"] == "user:tester"
    # human-reviewed items come first
    assert items(seeded_db, pid2)[0]["reason"] == "human-reviewed"


def test_review_decision_invalidated_by_changed_content(seeded_db, settings):
    r_old = insert_result(seeded_db, "c-un-1", FIN, "REVIEW", content_hash="sha256:before-edit")
    insert_review(seeded_db, "c-un-1", r_old, "accept")
    insert_result(seeded_db, "c-un-1", FIN, "REVIEW")  # re-classified after the conversation changed
    assert items(seeded_db, generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)) == []


def test_review_decision_survives_reclassification_of_same_content(seeded_db, settings):
    r_old = insert_result(seeded_db, "c-un-1", FIN, "REVIEW", created_at="2026-01-01T00:00:00Z")
    insert_review(seeded_db, "c-un-1", r_old, "accept", created_at="2026-01-02T00:00:00Z")
    insert_result(seeded_db, "c-un-1", PRX, "REVIEW")  # same content, new run
    [it] = items(seeded_db, generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open))
    assert it["to_value"] == FIN  # what the human accepted, not the new run's target


def test_human_no_match_vetoes_auto_move(seeded_db, settings):
    set_sharing(seeded_db, FIN, "private")
    rid = insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")
    insert_review(seeded_db, "c-un-1", rid, "no_match")
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    assert items(seeded_db, pid) == []
    assert _plan(seeded_db, pid)[1]["skipped"] == {"human_no_match": 1}


def test_skip_conversation_already_in_target(seeded_db, settings):
    set_sharing(seeded_db, FIN, "private")
    rid = insert_result(seeded_db, "c-un-1", FIN, "REVIEW", current=None)
    insert_review(seeded_db, "c-un-1", rid, "accept")
    with seeded_db.tx() as c:  # the user already moved it
        c.execute("UPDATE conversations SET current_project_id = ? WHERE id = 'c-un-1'", (FIN,))
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    assert items(seeded_db, pid) == []
    assert _plan(seeded_db, pid)[1]["skipped"] == {"already_in_target": 1}


def test_never_moves_into_shared_project(seeded_db, settings):
    set_sharing(seeded_db, FIN, "shared")
    r1 = insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")
    r5 = insert_result(seeded_db, "c-un-5", FIN, "REVIEW")
    insert_review(seeded_db, "c-un-5", r5, "accept")
    assert r1
    assert items(seeded_db, generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)) == []
    # explicit config + human review is the only way into a shared project; auto-move never
    settings.organizer.conversations.modify_shared_projects = True
    got = items(seeded_db, generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open))
    assert [(i["entity_id"], i["reason"]) for i in got] == [("c-un-5", "human-reviewed")]


def test_renames(seeded_db, settings):
    insert_name_proposal(seeded_db, FIN, "Personal Finance & Investments")
    insert_name_proposal(seeded_db, P3D, "3D Printing – Bambu", status="review")
    insert_name_proposal(seeded_db, PRX, "Finance")                 # collides with FIN's name
    insert_name_proposal(seeded_db, HOME, "בית ומשכנתא")
    set_sharing(seeded_db, HOME, "shared")                          # never renamed
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    got = items(seeded_db, pid)
    assert [(i["kind"], i["entity_id"], i["from_value"], i["to_value"]) for i in got] == [
        ("rename", FIN, "Finance", "Personal Finance & Investments")]
    assert got[0]["reason"] == "approved rename" and got[0]["deep_link"] is None  # no slug known
    assert _plan(seeded_db, pid)[1]["skipped"] == {"rename_name_collision": 1, "rename_shared_project": 1}


def test_batch_limit_and_overflow(seeded_db, settings):
    settings.organizer.execution.max_operations_per_batch = 2
    for p in (FIN, P3D, PRX):
        set_sharing(seeded_db, p, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE", confidence=0.93)
    insert_result(seeded_db, "c-un-2", P3D, "AUTO_MOVE", confidence=0.99)
    insert_result(seeded_db, "c-un-3", PRX, "AUTO_MOVE", confidence=0.95)
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    got = items(seeded_db, pid)
    assert [i["entity_id"] for i in got] == ["c-un-2", "c-un-3"]  # highest confidence first
    assert [i["seq"] for i in got] == [1, 2]
    summary = _plan(seeded_db, pid)[1]
    assert summary["overflow"] == 1 and "max_operations_per_batch=2" in summary["overflow_note"]


def test_supersede_and_dedupe_across_plans(seeded_db, settings):
    for p in (FIN, P3D):
        set_sharing(seeded_db, p, "private")
    insert_result(seeded_db, "c-un-1", FIN, "AUTO_MOVE")
    insert_result(seeded_db, "c-un-2", P3D, "AUTO_MOVE")
    p1 = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    i1 = {i["entity_id"]: i for i in items(seeded_db, p1)}
    mark_item(seeded_db, p1, i1["c-un-1"]["id"], "marked_applied", actor="user:tester")

    p2 = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    assert _plan(seeded_db, p1)[0]["status"] == "superseded"
    after = {i["entity_id"]: i["status"] for i in items(seeded_db, p1)}
    assert after == {"c-un-1": "marked_applied", "c-un-2": "superseded"}
    # the marked item is not repeated, the pending one is
    i2 = items(seeded_db, p2)
    assert [i["entity_id"] for i in i2] == ["c-un-2"]
    assert i2[0]["idempotency_key"] == i1["c-un-2"]["idempotency_key"]
    summary = _plan(seeded_db, p2)[1]
    assert summary["superseded_plans"] == [p1] and summary["skipped"] == {"already_applied": 1}
    assert "plan.superseded" in audit_actions(seeded_db)


def test_rollback_plans_are_not_superseded(seeded_db, settings):
    with seeded_db.tx() as c:
        c.execute("INSERT INTO plans (id, created_at, mode, status, kind) VALUES ('plan_rb', '2026-01-01', "
                  "'dry_run', 'ready', 'rollback')")
    generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    assert seeded_db.scalar("SELECT status FROM plans WHERE id = 'plan_rb'") == "ready"


def test_empty_plan_and_live_mode(seeded_db, settings):
    settings.organizer.execution.dry_run = False
    pid = generate_plan(seeded_db, settings, actor="system", gate_status_fn=gate_open)
    plan, summary = _plan(seeded_db, pid)
    assert plan["mode"] == "live" and summary["items"] == 0 and summary["overflow"] == 0
