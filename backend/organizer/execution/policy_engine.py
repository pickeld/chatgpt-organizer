"""Deterministic decision and policy engine (spec §7). The ONLY place decisions are made.

Shared by the classifier pipeline (to label results), the planner, the executor, the API, the CLI and MCP.
No model output can bypass it: it re-derives everything from numbers and facts.
"""

from __future__ import annotations

from ..config import ClassificationCfg
from ..models import NO_MATCH, ClassificationResult, Decision, PolicyDecision, PolicyState, VerificationStatus

# Thresholds are inclusive (spec: ">= 0.90", ">= 0.15"). Differences of floats are not exact
# (0.95 - 0.80 == 0.1499999999999999), so comparisons allow this much rounding error.
_EPS = 1e-9


def _ge(value: float, threshold: float) -> bool:
    return value >= threshold - _EPS


def _is_no_match(target: str | None) -> bool:
    return target is None or target == NO_MATCH


def eligible(result: ClassificationResult, state: PolicyState, policy: ClassificationCfg) -> bool:
    """Literal translation of the spec's `eligible()`; every AUTO_MOVE gate."""
    return (
        not _is_no_match(result.target_project_id)
        and result.calibrated_confidence is not None
        and _ge(result.calibrated_confidence, policy.auto_move_threshold)
        and _ge(result.calibrated_confidence - (result.runner_up_confidence or 0.0), policy.minimum_candidate_margin)
        and result.verification_status == VerificationStatus.PASS
        and state.target_exists
        and state.target_active
        and state.target_shared is False
        and state.permissions_verified
        and state.privacy_verified
        and state.source_unchanged
        and not state.already_applied
    )


def evaluate(
    result: ClassificationResult,
    state: PolicyState,
    policy: ClassificationCfg,
    *,
    calibration_ready: bool,
) -> PolicyDecision:
    """Map a classification result + world state to a decision with reasons.

    `calibration_ready` is False until the release gate (spec §17) passes; then no result can be AUTO_MOVE,
    because uncalibrated scores are not probabilities.
    """
    reasons: list[str] = []
    conf = result.calibrated_confidence
    score = conf if conf is not None else result.raw_score

    # Blocking conditions first (spec §7 last bullet).
    if not state.content_available:
        return PolicyDecision(decision=Decision.BLOCKED, eligible=False, reasons=["conversation content missing"])
    if not state.snapshot_fresh:
        return PolicyDecision(decision=Decision.BLOCKED, eligible=False, reasons=["snapshot is stale; re-import"])

    # No match / abstain.
    if _is_no_match(result.target_project_id):
        return PolicyDecision(decision=Decision.NO_MATCH, eligible=False, reasons=["best candidate is NO_MATCH"])

    # Existing correct assignment: no operation.
    if result.current_project_id is not None and result.target_project_id == result.current_project_id:
        return PolicyDecision(decision=Decision.ALREADY_CORRECT, eligible=False,
                              reasons=["already in the predicted project"])

    if score is None or not _ge(score, policy.review_threshold):
        return PolicyDecision(
            decision=Decision.NO_CHANGE,
            eligible=False,
            reasons=[f"confidence {_fmt(score)} below review threshold {policy.review_threshold:.2f}"],
        )

    # Gate checks, collected so the UI can explain exactly why something is not eligible.
    if not calibration_ready or conf is None:
        reasons.append("calibration not validated: live auto-move disabled until the release gate passes")
    elif not _ge(conf, policy.auto_move_threshold):
        reasons.append(f"calibrated confidence {conf:.2f} < {policy.auto_move_threshold:.2f}")
    margin = (score or 0.0) - (result.runner_up_confidence or 0.0)
    if not _ge(margin, policy.minimum_candidate_margin):
        reasons.append(f"margin {margin:.2f} over runner-up < {policy.minimum_candidate_margin:.2f}")
    if result.verification_status != VerificationStatus.PASS:
        reasons.append(f"independent verification {result.verification_status.value}")
    if not state.target_exists or not state.target_active:
        reasons.append("target project missing or inactive")
    # Unknown sharing and unverified permissions yield REVIEW with reasons, not BLOCKED, on purpose. The export has
    # no sharing information, so "unknown" is the default for every project until the user records it; mapping it
    # to BLOCKED would empty the review queue and hide every suggestion. Spec §7 "block execution" is enforced at
    # execution time instead, fail closed: eligible() requires target_shared is False, the planner never plans an
    # auto-move into such a target, and the executor's destination check (executor.destination_blocker) refuses
    # any automated write, including human-reviewed moves, unless the provider or the local record says private.
    if state.target_shared is None:
        reasons.append("target sharing status unknown")
    elif state.target_shared:
        reasons.append("target project is shared (never auto-move into shared projects)")
    if not state.permissions_verified:
        reasons.append("permissions not verified")
    if not state.privacy_verified:
        reasons.append("privacy not verified")
    if not state.source_unchanged:
        reasons.append("conversation changed since classification")
    if state.already_applied:
        reasons.append("already applied")
    if result.current_project_id is not None:
        reasons.append("conversation already in another project: needs explicit evidence against it (review)")

    ok = eligible(result, state, policy) and calibration_ready and result.current_project_id is None
    if ok:
        return PolicyDecision(decision=Decision.AUTO_MOVE, eligible=True, reasons=["all gates passed"])
    if state.already_applied:
        return PolicyDecision(decision=Decision.NO_CHANGE, eligible=False, reasons=reasons)
    return PolicyDecision(decision=Decision.REVIEW, eligible=False, reasons=reasons)


def _fmt(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.2f}"
