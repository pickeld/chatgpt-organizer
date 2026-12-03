"""Reading and writing `classification_results` rows as `models.ClassificationResult`."""

from __future__ import annotations

import sqlite3
from typing import Any

from ..models import NO_MATCH, Candidate, ClassificationResult, Decision, Evidence, VerificationStatus
from ..storage.db import Database, dumps, loads, new_id, utcnow

# Reasons the classification pipeline adds next to the policy engine's own start with NOTE; a result written
# because classification itself failed starts with ERROR_NOTE (such results are retried on the next run).
NOTE = "pipeline: "
ERROR_NOTE = NOTE + "classification failed"


MEMBERSHIP_UNKNOWN_NOTE = NOTE + "current project membership is unknown in the source"

# Live sync previews: a classification run with `provisional = 1` (its stats say `provisional: true` and its
# fingerprint carries this prefix, so the next ordinary pass re-classifies). Its results are shown, badged, but never
# feed planning, evaluation or calibration.
PROVISIONAL_PREFIX = "provisional:"
PROVISIONAL_RUNS_SQL = "SELECT id FROM classification_runs WHERE provisional = 1"


def provisional_sql(alias: str = "r") -> str:
    """SQL condition: the result row `alias` comes from a provisional run (a primary-key lookup of its run)."""
    return (f"({alias}.run_id IS NOT NULL AND "  # noqa: S608 - `alias` is a column alias of ours
            f"COALESCE((SELECT pr.provisional FROM classification_runs pr WHERE pr.id = {alias}.run_id), 0) = 1)")


def not_provisional(alias: str = "r") -> str:
    """SQL condition: the result row `alias` does not come from a provisional run."""
    return f"(NOT {provisional_sql(alias)})"


def provisional_runs(db: Database) -> set[str]:
    return {r[0] for r in db.query(PROVISIONAL_RUNS_SQL)}


def stale_preview_sql(conv: str = "c.id") -> str:
    """SQL condition with one parameter (a live run id to spare, or NULL): the latest result of conversation `conv`
    is a preview of another live run. Its import did not land (a failure, a crash, a redeploy), so no full pass
    replaced it; the run still in progress keeps its own previews."""
    return ("EXISTS (SELECT 1 FROM classification_results lr JOIN classification_runs pr ON pr.id = lr.run_id "  # noqa: S608
            f"WHERE lr.conversation_id = {conv} AND lr.is_latest = 1 AND pr.provisional = 1 "
            "AND COALESCE(json_extract(pr.stats, '$.live_run_id'), '') != COALESCE(?, ''))")


def runner_up_probability(confidence: float, runner_calibrated: float | None) -> float | None:
    """Calibrated probability that the runner-up is the right project, on a sound basis.

    The calibrator models P(the *leader* is correct | raw score); passing the runner-up's raw score through it
    answers a different question ("how often is a leader with this score right?"). With isotonic plateaus or a
    steep Platt fit, leader and runner-up then get (nearly) the same value and the margin gate blocks confident,
    well-separated results. The runner-up can only be right when the leader is wrong, so its probability is at
    most ``1 - confidence``; the calibrated value of its own score is kept as a second upper bound. The spec's
    margin ``calibrated_confidence - runner_up_confidence >= minimum_candidate_margin`` then compares two
    probabilities of the same event space: it is ``>= 2 * confidence - 1`` at least, so a leader at the 0.90
    auto-move threshold clears a 0.15 margin unless the margin is configured above 0.80, and below the threshold
    the margin still reports a genuinely close runner-up (review reason). Uncalibrated (gate closed) results keep
    raw scores for both, where the margin is the raw-score gap.
    """
    if runner_calibrated is None:
        return None
    return max(0.0, min(1.0 - confidence, float(runner_calibrated)))


def is_error_result(result: ClassificationResult) -> bool:
    return any(r.startswith(ERROR_NOTE) for r in result.decision_reasons)


def result_from_row(r: sqlite3.Row) -> ClassificationResult:
    return ClassificationResult(
        id=r["id"],
        conversation_id=r["conversation_id"],
        current_project_id=r["current_project_id"],
        target_project_id=r["target_project_id"],
        raw_score=r["raw_score"],
        calibrated_confidence=r["confidence"],
        runner_up_project_id=r["runner_up_project_id"],
        runner_up_confidence=r["runner_up_confidence"],
        candidates=[Candidate.model_validate(c) for c in loads(r["candidates"], []) or []],
        verification_status=VerificationStatus(r["verification_status"]),
        verifier_notes=r["verifier_notes"] or "",
        evidence=[Evidence.model_validate(e) for e in loads(r["evidence"], []) or []],
        contradictions=list(loads(r["contradictions"], []) or []),
        reasoning_summary=r["reasoning_summary"] or "",
        decision=Decision(r["decision"]),
        decision_reasons=list(loads(r["decision_reasons"], []) or []),
        profile_version=r["profile_version"],
        model_version=r["model_version"] or "",
        calibrator_id=r["calibrator_id"],
        content_hash=r["content_hash"],
    )


def latest_row(db: Database, conv_id: str) -> sqlite3.Row | None:
    return db.one(
        "SELECT * FROM classification_results WHERE conversation_id = ? AND is_latest = 1 "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (conv_id,),
    )


def latest_result(db: Database, conv_id: str) -> ClassificationResult | None:
    r = latest_row(db, conv_id)
    return None if r is None else result_from_row(r)


def write_result(db: Database, run_id: str | None, result: ClassificationResult) -> str:
    """Insert `result` as the conversation's latest result (older ones get is_latest = 0); sets and returns its
    new id. A NO_MATCH runner-up is stored as the literal ``"NO_MATCH"`` in ``runner_up_project_id``."""
    rid = new_id("res")
    leader = next((c for c in result.candidates
                   if c.project_id == (result.target_project_id or NO_MATCH)), None)
    row: dict[str, Any] = {
        "id": rid,
        "run_id": run_id,
        "conversation_id": result.conversation_id,
        "current_project_id": result.current_project_id,
        "target_project_id": result.target_project_id,
        "raw_score": result.raw_score,
        "confidence": result.calibrated_confidence,
        "runner_up_project_id": result.runner_up_project_id,
        "runner_up_confidence": result.runner_up_confidence,
        "candidates": dumps([c.model_dump() for c in result.candidates]),
        "features": dumps(leader.features if leader else {}),
        "evidence": dumps([e.model_dump() for e in result.evidence]),
        "contradictions": dumps(result.contradictions),
        "reasoning_summary": result.reasoning_summary,
        "verification_status": result.verification_status.value,
        "verifier_notes": result.verifier_notes,
        "decision": result.decision.value,
        "decision_reasons": dumps(result.decision_reasons),
        "model_version": result.model_version,
        "profile_version": result.profile_version,
        "calibrator_id": result.calibrator_id,
        "content_hash": result.content_hash,
        "is_latest": 1,
        "created_at": utcnow(),
    }
    cols = ", ".join(row)
    with db.tx() as c:
        c.execute("UPDATE classification_results SET is_latest = 0 WHERE conversation_id = ? AND is_latest = 1",
                  (result.conversation_id,))
        c.execute(f"INSERT INTO classification_results ({cols}) VALUES ({', '.join('?' * len(row))})",  # noqa: S608
                  tuple(row.values()))
    result.id = rid
    return rid
