"""Release gate (spec §17): live auto-move stays disabled unless the latest held-out evaluation passes.

The gate is open only when ALL of these hold for the latest evaluation run, checked against the *current*
``calibration`` settings:

- at least ``min_heldout_labels`` human-reviewed (review/import) held-out labels were evaluated;
- expected calibration error <= ``max_ece``;
- auto-move precision >= ``min_auto_move_precision`` (measured: at least one held-out auto-move);
- an active calibrator exists and was produced by that run.

Every failing condition is explained in plain language in ``reasons``.
"""

from __future__ import annotations

from typing import Any

from ..config import CalibrationCfg, Settings
from ..storage.db import Database, loads

NO_RUN_REASON = "no evaluation run yet: review conversations (or import labels), then run calibration"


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
    if p is None:
        reasons.append("no held-out conversation would be auto-moved, so auto-move precision cannot be measured")
    elif p < cfg.min_auto_move_precision:
        ci = metrics.get("precision_auto_ci") or [None, None]
        ci_txt = f", 95% CI {ci[0]:.1%}-{ci[1]:.1%}" if ci[0] is not None else ""
        reasons.append(
            f"auto-move precision {p:.1%} ({n_auto} held-out moves{ci_txt}) is below the required "
            f"{cfg.min_auto_move_precision:.0%}"
        )
    return reasons


def gate_report(db: Database, settings: Settings) -> dict[str, Any]:
    """`release_gate_status` plus the numbers behind it (for the calibration page and logs)."""
    cfg = settings.organizer.calibration
    run = db.one("SELECT * FROM evaluation_runs ORDER BY created_at DESC, rowid DESC LIMIT 1")
    active = db.one("SELECT id, evaluation_run_id FROM calibrators WHERE is_active = 1 "
                    "ORDER BY created_at DESC LIMIT 1")
    reasons: list[str] = []
    metrics: dict[str, Any] = {}
    if run is None:
        reasons.append(NO_RUN_REASON)
    else:
        metrics = loads(run["metrics"], {}) or {}
        reasons += metric_reasons(metrics, cfg)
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
        "active_calibrator_id": active["id"] if active is not None else None,
    }


def release_gate_status(db: Database, settings: Settings) -> dict[str, Any]:
    """{"open": bool, "reasons": [str]} (ARCHITECTURE contract)."""
    rep = gate_report(db, settings)
    return {"open": rep["open"], "reasons": rep["reasons"]}
