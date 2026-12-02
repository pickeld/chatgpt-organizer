"""Dry-run plan (manifest) generation (spec §7, §15, §19).

``generate_plan`` turns the latest classification results and approved name proposals into an ordered list of
plan items. It never changes account state and never calls a model. What goes in:

* ``move`` items for results whose decision is ``AUTO_MOVE`` and that still pass every gate of
  ``policy_engine.eligible`` against the current local state (unchanged content, known current membership,
  target exists / active / private, not already applied). Reason ``"auto-move"``.
* ``move`` items for any latest result that a human accepted or re-targeted in the review queue
  (``review_decisions.action`` ``accept`` / ``choose``, valid while the conversation content is unchanged).
  Reason ``"human-reviewed"``; a human ``no_match`` vetoes an ``AUTO_MOVE``. Moves into a shared project
  are only planned for human-reviewed items and only when ``conversations.modify_shared_projects`` is on.
* ``rename`` items for approved name proposals (``name_proposals.status = 'approved'``), never for shared
  projects and never when the new name collides with another project's name.

Skipped: conversations already in the target project, items whose idempotency key was already verified,
marked applied or successfully executed in an earlier plan, and everything beyond
``execution.max_operations_per_batch`` (counted in ``summary.overflow``; they come back in the next plan).
Older ``organize`` plans that are still ``ready`` / ``partially_applied`` are superseded, and their pending
items too. Rollback plans (``plans.kind = 'rollback'``) are left alone.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..config import Settings
from ..models import ClassificationResult, Decision, PolicyState, VerificationStatus
from ..storage.db import Database, dumps, loads, new_id, utcnow
from . import policy_engine
from ._common import (
    MARKED_APPLIED,
    PENDING,
    PLAN_PARTIAL,
    PLAN_READY,
    PLAN_SUPERSEDED,
    SUPERSEDED,
    VERIFIED,
    idempotency_key,
)
from .deep_links import conversation_link, project_link_from_db

REASON_AUTO = "auto-move"
REASON_HUMAN = "human-reviewed"
REASON_RENAME = "approved rename"

_HUMAN_ACTIONS = ("accept", "choose")


@dataclass
class _Candidate:
    kind: str
    entity_id: str
    from_value: str | None
    to_value: str | None
    confidence: float | None
    reason: str
    evidence: list[Any]
    version: str | int | None
    result_id: str | None = None
    priority: int = 0
    deep_link: str | None = None
    key: str = field(init=False, default="")

    def __post_init__(self) -> None:
        self.key = idempotency_key(self.kind, self.entity_id, self.from_value, self.to_value, self.version)


def generate_plan(db: Database, settings: Settings, *, actor: str) -> str:
    """Build a dry-run plan from the latest results and approved names; return its id."""
    cfg = settings.organizer
    skipped: dict[str, int] = {}

    def skip(why: str) -> None:
        skipped[why] = skipped.get(why, 0) + 1

    projects = {r["id"]: r for r in db.query("SELECT * FROM projects")}
    done_keys = _already_done_keys(db)
    candidates: list[_Candidate] = []
    candidates += _move_candidates(db, settings, projects, skip)
    candidates += _rename_candidates(db, projects, skip)

    # Dedupe: same key twice in this plan, or already done in an earlier plan.
    unique: list[_Candidate] = []
    seen: set[str] = set()
    for c in sorted(candidates, key=lambda c: (c.priority, -(c.confidence or 0.0), c.kind, c.entity_id)):
        if c.key in seen:
            skip("duplicate_in_plan")
            continue
        if c.key in done_keys:
            skip("already_applied")
            continue
        seen.add(c.key)
        unique.append(c)

    limit = max(0, cfg.execution.max_operations_per_batch)
    selected, overflow = unique[:limit], unique[limit:]

    plan_id = new_id("plan")
    now = utcnow()
    snapshot_id = db.scalar("SELECT id FROM snapshots ORDER BY created_at DESC, rowid DESC LIMIT 1")
    summary: dict[str, Any] = {
        "items": len(selected),
        "moves": sum(1 for c in selected if c.kind == "move"),
        "renames": sum(1 for c in selected if c.kind == "rename"),
        "by_reason": _count(c.reason for c in selected),
        "skipped": dict(sorted(skipped.items())),
        "overflow": len(overflow),
        "overflow_note": (f"{len(overflow)} more eligible item(s) exceed max_operations_per_batch={limit}; "
                          "they will be planned after this batch is done") if overflow else None,
        "max_operations_per_batch": limit,
        "superseded_plans": [],
    }
    config = {
        "classification": cfg.classification.model_dump(),
        "execution": cfg.execution.model_dump(),
        "modify_shared_projects": cfg.conversations.modify_shared_projects,
    }

    with db.tx() as c:
        old = [r["id"] for r in c.execute(
            "SELECT id FROM plans WHERE kind = 'organize' AND status IN (?, ?)", (PLAN_READY, PLAN_PARTIAL))]
        for pid in old:
            c.execute("UPDATE plans SET status = ? WHERE id = ?", (PLAN_SUPERSEDED, pid))
            c.execute("UPDATE plan_items SET status = ?, status_reason = ? WHERE plan_id = ? AND status = ?",
                      (SUPERSEDED, f"superseded by {plan_id}", pid, PENDING))
        summary["superseded_plans"] = old
        c.execute(
            "INSERT INTO plans (id, created_at, mode, status, snapshot_id, summary, config, kind) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (plan_id, now, "dry_run" if cfg.execution.dry_run else "live", PLAN_READY, snapshot_id,
             dumps(summary), dumps(config), "organize"),
        )
        for seq, cand in enumerate(selected, start=1):
            c.execute(
                "INSERT INTO plan_items (id, plan_id, seq, kind, entity_id, from_value, to_value, confidence, "
                "result_id, reason, evidence, idempotency_key, deep_link, status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_id("item"), plan_id, seq, cand.kind, cand.entity_id, cand.from_value, cand.to_value,
                 cand.confidence, cand.result_id, cand.reason, dumps(cand.evidence), cand.key, cand.deep_link,
                 PENDING),
            )
    for pid in old:
        db.audit(actor, "plan.superseded", "plan", pid, {"superseded_by": plan_id})
    db.audit(actor, "plan.generated", "plan", plan_id, summary)
    return plan_id


# --------------------------------------------------------------------------- candidates


def _already_done_keys(db: Database) -> set[str]:
    keys = {r[0] for r in db.query(
        "SELECT idempotency_key FROM plan_items WHERE status IN (?, ?)", (VERIFIED, MARKED_APPLIED))}
    keys |= {r[0] for r in db.query("SELECT idempotency_key FROM operations WHERE status = 'succeeded'")}
    return keys


def _sharing(project: Any) -> bool | None:
    s = (project["sharing_status"] or "unknown").lower()
    return {"shared": True, "private": False}.get(s)


def _result_model(row: Any) -> ClassificationResult:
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


def _latest_human_decisions(db: Database) -> dict[str, Any]:
    """latest result id -> the latest effective review decision for that conversation.

    A decision stays valid across re-classification as long as the conversation content is unchanged (the
    reviewed result's content hash equals the latest one). ``skip`` decisions carry no information and are ignored.
    """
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
        "  OR (rd.result_id IS NULL AND rd.created_at >= cr.created_at)) "
        "ORDER BY rd.created_at, rd.rowid"
    )
    for r in rows:
        out[r["rid"]] = r  # later rows win
    return out


def _move_candidates(db: Database, settings: Settings, projects: dict[str, Any], skip: Any) -> list[_Candidate]:
    cfg = settings.organizer
    human = _latest_human_decisions(db)
    convs = {r["id"]: r for r in db.query(
        "SELECT id, current_project_id, content_hash, membership_known FROM conversations")}
    out: list[_Candidate] = []
    for row in db.query("SELECT * FROM classification_results WHERE is_latest = 1"):
        conv = convs.get(row["conversation_id"])
        if conv is None:
            skip("conversation_missing")
            continue
        decision_row = human.get(row["id"])
        if decision_row is not None and decision_row["action"] == "no_match":
            if row["decision"] == Decision.AUTO_MOVE.value:
                skip("human_no_match")
            continue
        if decision_row is not None and decision_row["action"] in _HUMAN_ACTIONS:
            target = (decision_row["reviewed_target"] if decision_row["action"] == "accept"
                      else decision_row["chosen_project_id"])
            reason, priority = REASON_HUMAN, 0
        elif row["decision"] == Decision.AUTO_MOVE.value:
            target = row["target_project_id"]
            reason, priority = REASON_AUTO, 1
        else:
            continue

        current = conv["current_project_id"]
        if not target or target == "NO_MATCH":
            skip("no_target")
            continue
        project = projects.get(target)
        if project is None or not project["is_active"]:
            skip("target_missing_or_inactive")
            continue
        if target == current:
            skip("already_in_target")
            continue
        shared = _sharing(project)
        if reason == REASON_AUTO:
            state = PolicyState(
                target_exists=True,
                target_active=bool(project["is_active"]),
                target_shared=shared,
                permissions_verified=True,  # manual path: the user acts with their own permissions
                privacy_verified=shared is False,
                source_unchanged=conv["content_hash"] == row["content_hash"],
                already_applied=False,  # handled by idempotency keys
            )
            result = _result_model(row)
            result.current_project_id = current
            if not state.source_unchanged:
                skip("stale_content")
                continue
            if not conv["membership_known"]:
                skip("membership_unknown")  # could be churn out of a project we cannot see
                continue
            if shared is not False:
                skip("shared_or_unknown_sharing_target")
                continue
            if not policy_engine.eligible(result, state, cfg.classification):
                skip("no_longer_eligible")
                continue
        elif shared is True and not cfg.conversations.modify_shared_projects:
            skip("shared_target")
            continue

        evidence = loads(row["evidence"], []) or []
        if reason == REASON_HUMAN:
            evidence = [{"review_decision_id": decision_row["id"], "reviewer": decision_row["reviewer"],
                         "action": decision_row["action"]}, *evidence]
        out.append(_Candidate(
            kind="move", entity_id=row["conversation_id"], from_value=current, to_value=target,
            confidence=row["confidence"] if row["confidence"] is not None else row["raw_score"],
            reason=reason, evidence=evidence, version=row["content_hash"], result_id=row["id"],
            priority=priority, deep_link=_safe_conv_link(row["conversation_id"]),
        ))
    return out


def _rename_candidates(db: Database, projects: dict[str, Any], skip: Any) -> list[_Candidate]:
    out: list[_Candidate] = []
    names_lower: dict[str, str] = {p["current_name"].casefold(): pid for pid, p in projects.items()}
    for row in db.query(
        "SELECT * FROM name_proposals WHERE status = 'approved' AND is_latest = 1 ORDER BY created_at, id"
    ):
        project = projects.get(row["project_id"])
        new_name = (row["proposed_name"] or "").strip()
        if project is None or not new_name:
            skip("rename_invalid")
            continue
        if _sharing(project) is True:
            skip("rename_shared_project")
            continue
        if new_name == project["current_name"]:
            skip("rename_already_applied")
            continue
        owner = names_lower.get(new_name.casefold())
        if owner is not None and owner != project["id"]:
            skip("rename_name_collision")
            continue
        version = row["profile_version"] if row["profile_version"] is not None else project["profile_version"]
        out.append(_Candidate(
            kind="rename", entity_id=project["id"], from_value=project["current_name"], to_value=new_name,
            confidence=row["calibrated_confidence"] if row["calibrated_confidence"] is not None
            else row["confidence"],
            reason=REASON_RENAME, evidence=loads(row["evidence"], []) or [], version=f"profile:{version}",
            priority=2, deep_link=project_link_from_db(db, project["id"]),
        ))
    return out


def _safe_conv_link(conv_id: str) -> str | None:
    try:
        return conversation_link(conv_id)
    except ValueError:
        return None


def _count(values: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return out
