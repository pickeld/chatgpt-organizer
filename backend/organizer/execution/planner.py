"""Dry-run plan (manifest) generation (spec §7, §15, §19).

``generate_plan`` turns the latest classification results and approved name proposals into an ordered list of
plan items. It never changes account state and never calls a model. What goes in:

* ``move`` items for results whose decision is ``AUTO_MOVE`` and that still pass every gate when re-derived now by
  ``policy_engine.evaluate`` (see ``_policy_check``): release gate open, live membership (a chat filed elsewhere by
  hand is not moved out again), current thresholds and margin, the calibrator still active, unchanged content,
  known membership, present in the source, target exists / active / private. Reason ``"auto-move"``.
* ``move`` items for any latest result that a human accepted or re-targeted in the review queue
  (``review_decisions.action`` ``accept`` / ``choose``, valid while the conversation content is unchanged).
  Reason ``"human-reviewed"``; a human ``no_match`` vetoes an ``AUTO_MOVE``. Moves into a shared project
  are only planned for human-reviewed items and only when ``conversations.modify_shared_projects`` is on.
* ``rename`` items for approved name proposals (``name_proposals.status = 'approved'``), never for shared
  projects and never when the new name collides with another project's name.
* Carried over: items of older plans whose automated operation has an uncertain outcome (operation still
  ``intent`` / ``applying`` / ``verifying`` / ``unknown``, e.g. a timeout or a crash mid-apply). They keep their
  idempotency key and come first, with status ``unknown``, so the next apply reconciles them against fresh state
  before any retry instead of stranding them in a superseded plan.

Skipped: provisional results (live sync previews, until the full pass replaces them), conversations missing from
the source (``missing_in_source``), conversations already in the target project, items whose idempotency key was already verified, marked applied or successfully executed in an earlier
plan, and everything beyond ``execution.max_operations_per_batch`` (counted in ``summary.overflow``; they come back
in the next plan). Older ``organize`` plans that are still ``ready`` / ``partially_applied`` (or ``applying`` with an
expired lease) are superseded, and their pending items too. Rollback plans (``plans.kind = 'rollback'``) are left
alone.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..classification.results import provisional_runs
from ..config import Settings
from ..models import Decision
from ..storage.db import Database, dumps, loads, new_id, utcnow
from ._common import (
    MARKED_APPLIED,
    OP_IN_FLIGHT,
    PENDING,
    PLAN_APPLYING,
    PLAN_PARTIAL,
    PLAN_READY,
    PLAN_SUPERSEDED,
    SUPERSEDED,
    UNKNOWN,
    VERIFIED,
    GateStatusFn,
    idempotency_key,
    lease_cutoff,
    release_gate,
    sharing_of,
)
from ._policy_check import (
    HUMAN_ACTIONS,
    active_calibrator_id,
    auto_move_skip_reason,
    human_target,
    latest_human_decisions,
)
from .deep_links import conversation_link, project_link_from_db

REASON_AUTO = "auto-move"
REASON_HUMAN = "human-reviewed"
REASON_RENAME = "approved rename"

_CARRIED_REASON = ("carried over: an earlier automated attempt has an uncertain outcome; apply reconciles it "
                   "against fresh state before any retry")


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
    carried_from: str | None = None  # plan item id this item continues (in-flight operation, uncertain outcome)
    key: str = field(init=False, default="")

    def __post_init__(self) -> None:
        self.key = idempotency_key(self.kind, self.entity_id, self.from_value, self.to_value, self.version)


def generate_plan(db: Database, settings: Settings, *, actor: str,
                  gate_status_fn: GateStatusFn | None = None) -> str:
    """Build a dry-run plan from the latest results and approved names; return its id.

    ``gate_status_fn`` overrides ``evaluation.gate.release_gate_status`` (tests). While the release gate is closed
    no ``auto-move`` item is planned (skip reason ``gate_closed``); human-reviewed moves and renames still are.
    """
    cfg = settings.organizer
    skipped: dict[str, int] = {}

    def skip(why: str) -> None:
        skipped[why] = skipped.get(why, 0) + 1

    gate_open, _gate_reasons = release_gate(db, settings, gate_status_fn)
    cutoff = lease_cutoff()
    old = [r["id"] for r in db.query(
        "SELECT id FROM plans WHERE kind = 'organize' AND (status IN (?, ?) "
        "OR (status = ? AND (claimed_at IS NULL OR claimed_at < ?)))",
        (PLAN_READY, PLAN_PARTIAL, PLAN_APPLYING, cutoff))]
    projects = {r["id"]: r for r in db.query("SELECT * FROM projects")}
    done_keys = _already_done_keys(db)
    carried = _in_flight_items(db, old, done_keys)
    candidates: list[_Candidate] = list(carried.values())
    candidates += _move_candidates(db, settings, projects, skip, gate_open=gate_open)
    candidates += _rename_candidates(db, projects, skip)

    # Dedupe: same key twice in this plan, or already done in an earlier plan. Carried-over items sort first.
    unique: list[_Candidate] = []
    seen: set[str] = set()
    for c in sorted(candidates, key=lambda c: (not c.carried_from, c.priority, -(c.confidence or 0.0), c.kind,
                                               c.entity_id)):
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
        "carried_over": sum(1 for c in selected if c.carried_from),
        "release_gate_open": gate_open,
        "superseded_plans": [],
    }
    config = {
        "classification": cfg.classification.model_dump(),
        "execution": cfg.execution.model_dump(),
        "modify_shared_projects": cfg.conversations.modify_shared_projects,
    }

    with db.tx() as c:
        for pid in old:
            c.execute("UPDATE plans SET status = ? WHERE id = ?", (PLAN_SUPERSEDED, pid))
            c.execute("UPDATE plan_items SET status = ?, status_reason = ? WHERE plan_id = ? AND status = ?",
                      (SUPERSEDED, f"superseded by {plan_id}", pid, PENDING))
        for cand in selected:
            if cand.carried_from:
                c.execute("UPDATE plan_items SET status = ?, status_reason = ? WHERE id = ?",
                          (SUPERSEDED, f"carried over to {plan_id} (uncertain outcome; reconciled on apply)",
                           cand.carried_from))
        for cand in overflow:
            if cand.carried_from:  # stays 'unknown' in its old plan, so the next plan carries it again
                c.execute("UPDATE plan_items SET status = ?, status_reason = ? WHERE id = ?",
                          (UNKNOWN, "uncertain outcome; carried into a later plan (batch limit)", cand.carried_from))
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
                "result_id, reason, evidence, idempotency_key, deep_link, status, status_reason) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_id("item"), plan_id, seq, cand.kind, cand.entity_id, cand.from_value, cand.to_value,
                 cand.confidence, cand.result_id, cand.reason, dumps(cand.evidence), cand.key, cand.deep_link,
                 UNKNOWN if cand.carried_from else PENDING,
                 _CARRIED_REASON if cand.carried_from else None),
            )
    for pid in old:
        db.audit(actor, "plan.superseded", "plan", pid, {"superseded_by": plan_id})
    db.audit(actor, "plan.generated", "plan", plan_id, summary)
    return plan_id


# --------------------------------------------------------------------------- candidates


def _in_flight_items(db: Database, superseding: list[str], done_keys: set[str]) -> dict[str, _Candidate]:
    """Items whose automated operation is still in flight, from plans superseded now or earlier (key -> item).

    Without this, an item with an uncertain outcome (or a pending item of a plan that crashed mid-apply) would be
    stranded: its plan can no longer be applied, and the pipeline counts the in-flight move as applied, so no new
    plan would contain it and its operation would never be reconciled.
    """
    marks = ",".join("?" * len(OP_IN_FLIGHT))
    plan_filter = "p.status = ?" + (f" OR p.id IN ({','.join('?' * len(superseding))})" if superseding else "")
    rows = db.query(
        "SELECT pi.* FROM plan_items pi JOIN plans p ON p.id = pi.plan_id "  # noqa: S608 - placeholders only
        "JOIN operations o ON o.idempotency_key = pi.idempotency_key "
        f"WHERE p.kind = 'organize' AND ({plan_filter}) AND pi.status IN (?, ?) "
        f"AND o.status IN ({marks}) ORDER BY p.created_at, pi.seq",
        (PLAN_SUPERSEDED, *superseding, PENDING, UNKNOWN, *OP_IN_FLIGHT),
    )
    out: dict[str, _Candidate] = {}
    for r in rows:
        if r["idempotency_key"] in done_keys or r["idempotency_key"] in out:
            continue
        cand = _Candidate(kind=r["kind"], entity_id=r["entity_id"], from_value=r["from_value"],
                          to_value=r["to_value"], confidence=r["confidence"], reason=r["reason"],
                          evidence=loads(r["evidence"], []) or [], version=None, result_id=r["result_id"],
                          deep_link=r["deep_link"], carried_from=r["id"])
        cand.key = r["idempotency_key"]  # keep the original key: it is how the operation is found again
        out[cand.key] = cand
    return out


def _already_done_keys(db: Database) -> set[str]:
    keys = {r[0] for r in db.query(
        "SELECT idempotency_key FROM plan_items WHERE status IN (?, ?)", (VERIFIED, MARKED_APPLIED))}
    keys |= {r[0] for r in db.query("SELECT idempotency_key FROM operations WHERE status = 'succeeded'")}
    return keys


def _move_candidates(db: Database, settings: Settings, projects: dict[str, Any], skip: Any, *,
                     gate_open: bool) -> list[_Candidate]:
    cfg = settings.organizer
    human = latest_human_decisions(db)
    active_cal = active_calibrator_id(db)
    convs = {r["id"]: r for r in db.query(
        "SELECT id, current_project_id, content_hash, membership_known, missing_in_source FROM conversations")}
    out: list[_Candidate] = []
    provisional = provisional_runs(db)
    for row in db.query("SELECT * FROM classification_results WHERE is_latest = 1"):
        if row["run_id"] in provisional:
            skip("provisional")  # a live sync preview: shown, never planned; the full pass replaces it
            continue
        conv = convs.get(row["conversation_id"])
        if conv is None:
            skip("conversation_missing")
            continue
        if conv["missing_in_source"]:
            skip("missing_in_source")  # deleted in ChatGPT (absent from a complete export): stale snapshot
            continue
        decision_row = human.get(row["id"])
        if decision_row is not None and decision_row["action"] == "no_match":
            if row["decision"] == Decision.AUTO_MOVE.value:
                skip("human_no_match")
            continue
        if decision_row is not None and decision_row["action"] in HUMAN_ACTIONS:
            target = human_target(decision_row)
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
        shared = sharing_of(project)
        if reason == REASON_AUTO:
            # Re-derive the decision with the live membership, current thresholds, gate and calibrator: the
            # stored AUTO_MOVE may predate a manual move, a raised threshold or a closed gate.
            why = auto_move_skip_reason(row, conv, project, current=current, policy=cfg.classification,
                                        gate_open=gate_open, active_calibrator=active_cal)
            if why is not None:
                skip(why)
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
        if sharing_of(project) is True:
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
