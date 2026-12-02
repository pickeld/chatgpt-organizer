"""Release gate (spec §17): live auto-move stays disabled unless the latest held-out evaluation passes.

The gate is open only when ALL of these hold for the latest evaluation run, checked against the *current*
``calibration`` settings:

- at least ``min_heldout_labels`` human-reviewed (review/import) held-out labels were evaluated;
- expected calibration error <= ``max_ece``;
- auto-move precision >= ``min_auto_move_precision``, measured on at least ``MIN_HELDOUT_AUTO_MOVES`` held-out
  auto-moves, and the 95% Wilson lower bound of that precision >= ``MIN_AUTO_PRECISION_LOWER_BOUND`` (a handful of
  lucky moves is not evidence: 3/3 correct has a lower bound of about 44%);
- an active calibrator exists and was produced by that run;
- the run was validated on the *current* scoring pipeline: its ``scoring_fingerprint`` (classifier, verifier and
  embedder models, feature weights, scoring options) equals the current one. The pipeline passes its own
  fingerprint; other callers get the one of the latest succeeded classification run, i.e. the scale the stored
  results (and their decisions) are on. A calibrator fitted on one model's scores is never applied to another's.

Every failing condition is explained in plain language in ``reasons``.
"""

from __future__ import annotations

from typing import Any

from ..classification.confidence_calibrator import current_scoring_fingerprint
from ..config import CalibrationCfg, Settings
from ..storage.db import Database, loads

NO_RUN_REASON = "no evaluation run yet: review conversations (or import labels), then run calibration"
MIN_HELDOUT_AUTO_MOVES = 30
MIN_AUTO_PRECISION_LOWER_BOUND = 0.90
FINGERPRINT_MISSING_REASON = ("the latest evaluation does not record which models and scoring weights it validated: "
                              "run classification, then calibration again")
FINGERPRINT_CHANGED_REASON = ("the classification model, verifier, embedder or scoring weights changed since "
                              "calibration was validated: re-classify, then run calibration again")
NO_CLASSIFICATION_REASON = "no classification run records its model fingerprint yet: run classification first"


def metric_reasons(metrics: dict[str, Any], cfg: CalibrationCfg) -> list[str]:
    """Failing metric conditions of one evaluation (calibrator presence is checked separately)."""
    reasons: list[str] = []
    n = int(metrics.get("n") or 0)
    if n < cfg.min_heldout_labels:
        reasons.append(f"only {n} human-reviewed held-out labels; need {cfg.min_heldout_labels}")
    e = metrics.get("ece")
    if e is None:
        reasons.append("expected calibration error could not be measured (no held-out results)")
    elif e > cfg.max_ece:
        reasons.append(f"expected calibration error {e:.3f} is above the maximum {cfg.max_ece:.3f}")
    p = metrics.get("precision_auto")
    n_auto = int(metrics.get("n_auto") or 0)
    ci = metrics.get("precision_auto_ci") or [None, None]
    ci_txt = f", 95% CI {ci[0]:.1%}-{ci[1]:.1%}" if ci[0] is not None else ""
    if p is None:
        reasons.append("no held-out conversation would be auto-moved, so auto-move precision cannot be measured")
    elif p < cfg.min_auto_move_precision:
        reasons.append(
            f"auto-move precision {p:.1%} ({n_auto} held-out moves{ci_txt}) is below the required "
            f"{cfg.min_auto_move_precision:.0%}"
        )
    if p is not None and n_auto < MIN_HELDOUT_AUTO_MOVES:
        reasons.append(f"auto-move precision rests on only {n_auto} held-out moves; need {MIN_HELDOUT_AUTO_MOVES}")
    if p is not None and (ci[0] is None or ci[0] < MIN_AUTO_PRECISION_LOWER_BOUND):
        lo = f"{ci[0]:.1%}" if ci[0] is not None else "unknown"
        reasons.append(f"the 95% lower bound of auto-move precision ({lo}, {n_auto} held-out moves) is below "
                       f"{MIN_AUTO_PRECISION_LOWER_BOUND:.0%}")
    return reasons


def fingerprint_reasons(validated: str | None, current: str | None) -> list[str]:
    """Why a calibration validated on `validated` must not be used for scores produced under `current`."""
    if not validated:
        return [FINGERPRINT_MISSING_REASON]
    if not current:
        return [NO_CLASSIFICATION_REASON]
    if validated != current:
        return [FINGERPRINT_CHANGED_REASON]
    return []


def gate_report(db: Database, settings: Settings, *, scoring_fingerprint: str | None = None) -> dict[str, Any]:
    """`release_gate_status` plus the numbers behind it (for the calibration page and logs).

    ``scoring_fingerprint``: the fingerprint of the pipeline about to use the calibrator (the classification
    pipeline passes its own); by default the one of the latest succeeded classification run.
    """
    cfg = settings.organizer.calibration
    run = db.one("SELECT * FROM evaluation_runs ORDER BY created_at DESC, rowid DESC LIMIT 1")
    active = db.one("SELECT id, evaluation_run_id FROM calibrators WHERE is_active = 1 "
                    "ORDER BY created_at DESC LIMIT 1")
    current = scoring_fingerprint or current_scoring_fingerprint(db)
    reasons: list[str] = []
    metrics: dict[str, Any] = {}
    validated: str | None = None
    if run is None:
        reasons.append(NO_RUN_REASON)
    else:
        metrics = loads(run["metrics"], {}) or {}
        reasons += metric_reasons(metrics, cfg)
        config = loads(run["config"], {}) or {}
        validated = config.get("scoring_fingerprint") if isinstance(config, dict) else None
        reasons += fingerprint_reasons(validated, current)
    if active is None:
        reasons.append("no active calibrator: confidence scores are uncalibrated")
    elif run is not None and active["evaluation_run_id"] != run["id"]:
        reasons.append("the active calibrator was not validated by the latest evaluation run")
    return {
        "open": not reasons,
        "reasons": reasons,
        "evaluation_run_id": run["id"] if run is not None else None,
        "heldout_labels": int(metrics.get("n") or 0),
        "ece": metrics.get("ece"),
        "precision_auto": metrics.get("precision_auto"),
        "precision_auto_ci": metrics.get("precision_auto_ci"),
        "n_auto": int(metrics.get("n_auto") or 0),
        "active_calibrator_id": active["id"] if active is not None else None,
        "validated_fingerprint": validated,
        "current_fingerprint": current,
    }


def release_gate_status(db: Database, settings: Settings, *,
                        scoring_fingerprint: str | None = None) -> dict[str, Any]:
    """{"open": bool, "reasons": [str]} (ARCHITECTURE contract)."""
    rep = gate_report(db, settings, scoring_fingerprint=scoring_fingerprint)
    return {"open": rep["open"], "reasons": rep["reasons"]}
