"""Live policy re-checks shared by the planner and the executor (spec §7, §19).

A stored ``AUTO_MOVE`` decision describes the policy at classification time. Membership, thresholds, the active
calibrator, the release gate, human review decisions and the destination can all change after that. So the
planner re-derives the decision before it plans an item, and the executor does it again right before it writes,
always through ``policy_engine.evaluate`` with the *current* facts:

* the live membership (a conversation filed by hand in the meantime is "already in another project": review);
* the current thresholds and margin (``settings.organizer.classification``) and the release gate;
* the active calibrator (a confidence computed by a calibrator that is no longer active is not trusted);
* the conversation's content hash, ``membership_known`` and ``missing_in_source`` (stale snapshot: block);
* the destination's ``is_active`` and sharing status (only a verified private project is an automatic target).

The stored decision itself is never trusted: the classification pipeline may have turned it into ``NO_CHANGE``
because of an in-flight operation for the same move, which says nothing about whether the move is still right.
"""

from __future__ import annotations

from typing import Any

from ..config import ClassificationCfg
from ..models import ClassificationResult, Decision, PolicyState, VerificationStatus
from ..storage.db import Database
from . import policy_engine
from ._common import sharing_of

HUMAN_ACTIONS = ("accept", "choose")


def result_model(row: Any) -> ClassificationResult:
    """The policy-relevant fields of a ``classification_results`` row."""
    try:
        vs = VerificationStatus(row["verification_status"])
    except ValueError:
        vs = VerificationStatus.SKIPPED
    return ClassificationResult(
        conversation_id=row["conversation_id"],
        current_project_id=row["current_project_id"],
        target_project_id=row["target_project_id"],
        raw_score=row["raw_score"],
        calibrated_confidence=row["confidence"],
        runner_up_project_id=row["runner_up_project_id"],
        runner_up_confidence=row["runner_up_confidence"],
        verification_status=vs,
        content_hash=row["content_hash"],
    )


def latest_human_decisions(db: Database, conversation_id: str | None = None) -> dict[str, Any]:
    """latest result id -> the latest effective review decision for that conversation.

    A decision stays valid across re-classification as long as the conversation content is unchanged (the
    reviewed result's content hash equals the latest one). ``skip`` decisions carry no information and are ignored.
    Each row has ``reviewed_target``: the target of the reviewed result (what ``accept`` accepts).
    """
    where = " AND rd.conversation_id = ?" if conversation_id is not None else ""
    params: tuple[Any, ...] = (conversation_id,) if conversation_id is not None else ()
    out: dict[str, Any] = {}
    rows = db.query(
        "SELECT rd.id, rd.action, rd.chosen_project_id, rd.reviewer, cr.id AS rid, "
        "COALESCE(rr.target_project_id, CASE WHEN rd.result_id IS NULL THEN cr.target_project_id END) "
        "AS reviewed_target "
        "FROM review_decisions rd "
        "JOIN classification_results cr ON cr.conversation_id = rd.conversation_id AND cr.is_latest = 1 "
        "LEFT JOIN classification_results rr ON rr.id = rd.result_id "
        "WHERE rd.action != 'skip' AND ("
        "  (rd.result_id IS NOT NULL AND rr.content_hash = cr.content_hash) "
        "  OR (rd.result_id IS NULL AND rd.created_at >= cr.created_at))" + where +
        " ORDER BY rd.created_at, rd.rowid",
        params,
    )
    for r in rows:
        out[r["rid"]] = r  # later rows win
    return out


def human_target(decision_row: Any) -> str | None:
    """The project a human ``accept`` / ``choose`` decision points at (None for other actions)."""
    if decision_row is None or decision_row["action"] not in HUMAN_ACTIONS:
        return None
    return decision_row["reviewed_target"] if decision_row["action"] == "accept" else decision_row["chosen_project_id"]


def active_calibrator_id(db: Database) -> str | None:
    return db.scalar("SELECT id FROM calibrators WHERE is_active = 1 ORDER BY created_at DESC LIMIT 1")


def auto_move_skip_reason(
    result_row: Any,
    conv: Any,
    project: Any,
    *,
    current: str | None,
    policy: ClassificationCfg,
    gate_open: bool,
    active_calibrator: str | None,
) -> str | None:
    """None when an ``AUTO_MOVE`` of ``result_row`` still passes every gate now; otherwise a short reason.

    ``conv`` needs ``content_hash``, ``membership_known`` and ``missing_in_source``; ``project`` is the target's
    ``projects`` row (or None); ``current`` is the conversation's live membership.
    """
    if conv["missing_in_source"]:
        return "missing_in_source"
    if not gate_open:
        return "gate_closed"
    if conv["content_hash"] != result_row["content_hash"]:
        return "stale_content"
    if not conv["membership_known"]:
        return "membership_unknown"  # could be churn out of a project we cannot see
    if project is None or not project["is_active"]:
        return "target_missing_or_inactive"
    if sharing_of(project) is not False:
        return "shared_or_unknown_sharing_target"
    cal = result_row["calibrator_id"] if "calibrator_id" in result_row.keys() else None
    if cal is not None and cal != active_calibrator:
        return "calibrator_changed"  # the next classification run re-calibrates it
    result = result_model(result_row)
    result.current_project_id = current
    state = PolicyState(
        target_exists=True,
        target_active=True,
        target_shared=False,
        permissions_verified=True,  # the destination is a verified private project; the writer acts as the user
        privacy_verified=True,
        source_unchanged=True,
        already_applied=False,  # handled by idempotency keys
        content_available=True,
        snapshot_fresh=True,
    )
    decision = policy_engine.evaluate(result, state, policy, calibration_ready=True)
    if decision.decision == Decision.AUTO_MOVE:
        return None
    if current is not None:
        return "in_another_project"
    return "no_longer_eligible"
