"""Evaluation run (spec §17): fit calibrators on human labels and measure them on a held-out set.

1. Labels of the dataset are collected per conversation. Human labels (source ``review`` beats ``import``) may go
   to any split; ``weak_membership`` labels only ever count as training data and never enter calibration or test.
2. Groups (``labels.group_key``, else the conversation id) are split deterministically: groups holding human
   labels by ``GOLD_FRACTIONS`` (calibration / test; no human label is spent on the currently unused train split),
   weak-only groups go to train. Related conversations always share a split.
3. Each label is scored against a result the label could not have influenced, produced by the *current* scoring
   pipeline (``scoring_fingerprint`` of the latest succeeded classification run): the newest result of that
   pipeline whose ``current_project_id`` is the membership the conversation had when it was labelled (the result
   the reviewer saw, ``review_decisions.result_id``; else the newest result before the label). A result made after
   an approved move was applied scores a member against a profile built from its own content (ALREADY_CORRECT
   with an inflated score) and is never used. Labels without such a result are counted as stale and skipped.
   Correct means predicted target == label (NO_MATCH == NO_MATCH counts).
4. Platt and isotonic calibrators are fitted on the calibration split; the method with the lower grouped
   cross-validated (out-of-fold) log-loss on that split is chosen, so the test split stays untouched.
5. The chosen calibrator is evaluated on the test split (`metrics.compute_metrics`), the gate conditions are
   checked, and the run plus both calibrators are stored. The chosen calibrator becomes active only when every
   gate condition passes; a failing run deactivates all calibrators.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from ..classification.confidence_calibrator import (
    METHODS,
    Calibrator,
    current_scoring_fingerprint,
    deactivate_all,
    log_loss,
    run_scoring_fingerprint,
)
from ..classification.results import not_provisional, result_from_row, runner_up_probability
from ..config import Settings
from ..models import NO_MATCH, ClassificationResult
from ..storage.db import Database, dumps, new_id, utcnow
from .gate import NO_CLASSIFICATION_REASON, metric_reasons
from .labels import GOLD_SOURCES
from .metrics import EvalItem, compute_metrics, reliability_bins
from .splits import split_of, unit_hash

log = logging.getLogger(__name__)

Progress = Callable[[float, str], None] | None

GOLD_FRACTIONS: tuple[float, float, float] = (0.0, 0.5, 0.5)
CV_FOLDS = 5
MIN_CV_SAMPLES = 10
DEFAULT_METHOD = "platt"


@dataclass
class Labelled:
    conversation_id: str
    label: str | None          # None = NO_MATCH
    source: str
    group_key: str
    result: ClassificationResult
    language: str


@dataclass
class _Collected:
    gold: list[Labelled]
    weak: list[Labelled]
    unclassified: int = 0      # labels whose conversation has no usable result at all
    stale: int = 0             # results exist, but none from the current pipeline with the pre-label membership


def _membership_when_labelled(db: Database, cid: str, lab: Any) -> tuple[bool, str | None]:
    """(known, current_project_id at labelling time). Review labels: the result the reviewer decided on; other
    labels: the newest result created up to the label."""
    if lab["source"] == "review":
        r = db.one("SELECT r.current_project_id FROM review_decisions d "
                   "JOIN classification_results r ON r.id = d.result_id "
                   "WHERE d.conversation_id = ? AND d.action != 'skip' "
                   "ORDER BY d.created_at DESC, d.rowid DESC LIMIT 1", (cid,))
        if r is not None:
            return True, r["current_project_id"]
    r = db.one("SELECT current_project_id FROM classification_results WHERE conversation_id = ? AND created_at <= ? "
               "ORDER BY created_at DESC, rowid DESC LIMIT 1", (cid, lab["created_at"]))
    if r is not None:
        return True, r["current_project_id"]
    return False, None


def _collect(db: Database, dataset: str, scoring_fp: str | None) -> _Collected:
    rank = {"review": 0, "import": 1, "weak_membership": 2}
    best: dict[str, Any] = {}
    weak: dict[str, Any] = {}
    for r in db.query("SELECT * FROM labels WHERE dataset = ? ORDER BY created_at DESC", (dataset,)):
        if r["source"] in GOLD_SOURCES:
            cur = best.get(r["conversation_id"])
            if cur is None or rank[r["source"]] < rank[cur["source"]]:
                best[r["conversation_id"]] = r
        elif r["source"] == "weak_membership":
            weak.setdefault(r["conversation_id"], r)
    out = _Collected([], [])
    fps: dict[str | None, str | None] = {}

    def fp_of(run_id: str | None) -> str | None:
        if run_id not in fps:
            fps[run_id] = run_scoring_fingerprint(db, run_id)
        return fps[run_id]

    def build(rows: dict[str, Any], *, pre_label: bool) -> list[Labelled]:
        items = []
        for cid, lab in sorted(rows.items()):
            results = db.query("SELECT r.*, c.language AS conv_language FROM classification_results r "  # noqa: S608
                               "JOIN conversations c ON c.id = r.conversation_id "
                               f"WHERE r.conversation_id = ? AND r.raw_score IS NOT NULL AND {not_provisional('r')} "
                               "ORDER BY r.created_at DESC, r.rowid DESC", (cid,))
            if not results:
                out.unclassified += 1
                continue
            known, membership = _membership_when_labelled(db, cid, lab) if pre_label else (False, None)
            chosen = next((r for r in results
                           if (not known or r["current_project_id"] == membership)
                           and (scoring_fp is None or fp_of(r["run_id"]) == scoring_fp)), None)
            if chosen is None:
                out.stale += 1
                continue
            items.append(Labelled(cid, lab["project_id"], lab["source"], lab["group_key"] or cid,
                                  result_from_row(chosen), chosen["conv_language"] or "unknown"))
        return items

    out.gold = build(best, pre_label=True)
    # weak labels ARE the current membership: no pre-label state to restore
    out.weak = build({c: r for c, r in weak.items() if c not in best}, pre_label=False)
    return out


def _runner_raw(res: ClassificationResult) -> float | None:
    rid = res.runner_up_project_id
    if rid is None:
        return None
    c = next((c for c in res.candidates if c.project_id == rid), None)
    return c.combined_score if c is not None else None


def _items(rows: list[Labelled], cal: Calibrator | None) -> list[EvalItem]:
    out = []
    for lab in rows:
        res = lab.result
        raw = float(res.raw_score or 0.0)
        runner = _runner_raw(res)
        conf = cal.predict(raw) if cal is not None else raw
        # same basis as the live pipeline (classification.results.runner_up_probability)
        runner_conf = ((runner_up_probability(conf, cal.predict(runner)) if cal is not None else runner)
                       if runner is not None else None)
        out.append(EvalItem(
            conversation_id=lab.conversation_id,
            label=lab.label,
            predicted=res.target_project_id,
            current_project_id=res.current_project_id,
            raw_score=raw,
            confidence=float(conf),
            runner_up_confidence=runner_conf,
            verification_status=res.verification_status,
            ranking=[c.project_id for c in sorted(res.candidates, key=lambda c: -c.combined_score)]
            or [res.target_project_id or NO_MATCH],
            language=lab.language,
        ))
    return out


def _xy(rows: list[Labelled]) -> tuple[np.ndarray, np.ndarray]:
    x = np.array([float(r.result.raw_score or 0.0) for r in rows])
    y = np.array([1.0 if r.result.target_project_id == r.label else 0.0 for r in rows])
    return x, y


def select_method(rows: list[Labelled], *, folds: int = CV_FOLDS) -> tuple[str, dict[str, float | None]]:
    """Pick platt or isotonic by grouped out-of-fold log-loss on the calibration rows (platt on ties or when
    there are too few samples/groups to cross-validate)."""
    groups = sorted({r.group_key for r in rows})
    losses: dict[str, float | None] = dict.fromkeys(METHODS)
    if len(rows) < MIN_CV_SAMPLES or len(groups) < 3:
        return DEFAULT_METHOD, losses
    k = min(folds, len(groups))
    fold = {g: int(unit_hash(g, salt="calibration-cv") * k) for g in groups}
    x, y = _xy(rows)
    fold_of = np.array([fold[r.group_key] for r in rows])
    for m in METHODS:
        preds = np.full(len(rows), np.nan)
        for f in range(k):
            test = fold_of == f
            train = ~test
            if not test.any() or not train.any():
                continue
            preds[test] = Calibrator(m).fit(x[train], y[train]).predict(x[test])
        ok = ~np.isnan(preds)
        losses[m] = log_loss(preds[ok], y[ok]) if ok.any() else None
    scored = [(v, m != DEFAULT_METHOD, m) for m, v in losses.items() if v is not None]
    return (min(scored)[2] if scored else DEFAULT_METHOD), losses


def run_evaluation(db: Database, settings: Settings, *, dataset: str = "default",
                   progress: Progress = None) -> str:
    """Fit + evaluate calibrators; store the evaluation run (and calibrators). Returns the run id."""

    def report(frac: float, msg: str) -> None:
        if progress is not None:
            progress(frac, msg)

    cal_cfg = settings.organizer.calibration
    policy = settings.organizer.classification
    report(0.05, "collecting labels")
    scoring_fp = current_scoring_fingerprint(db)
    collected = _collect(db, dataset, scoring_fp)
    gold, weak = collected.gold, collected.weak

    gold_groups = {r.group_key for r in gold}
    splits: dict[str, list[Labelled]] = {"train": [], "calibration": [], "test": []}
    for r in gold:
        splits[split_of(r.group_key, GOLD_FRACTIONS)].append(r)
    weak_unused = 0
    for r in weak:
        # weak labels: training only, and never in a group that sits in a held-out split
        if r.group_key in gold_groups and split_of(r.group_key, GOLD_FRACTIONS) != "train":
            weak_unused += 1
            continue
        splits["train"].append(r)

    report(0.3, "fitting calibrators")
    cal_rows = splits["calibration"]
    method, cv_losses = select_method(cal_rows)
    fitted: dict[str, Calibrator] = {}
    if cal_rows:
        x, y = _xy(cal_rows)
        for m in METHODS:
            fitted[m] = Calibrator(m).fit(x, y)
    chosen = fitted.get(method)

    report(0.6, "evaluating on the held-out split")
    test_items = _items(splits["test"], chosen)
    metrics = compute_metrics(test_items, policy)
    metrics.update({
        "confidence_basis": "calibrated" if chosen is not None else "raw",
        "method": method if chosen is not None else None,
        "cv_log_loss": cv_losses,
        "n_train": len(splits["train"]),
        "n_calibration": len(cal_rows),
        "n_test": len(splits["test"]),
        "n_labels_gold": len(gold),
        "n_labels_weak": len(weak),
        "n_weak_unused": weak_unused,
        "n_labels_unclassified": collected.unclassified,
        "n_labels_stale": collected.stale,
    })
    reasons = metric_reasons(metrics, cal_cfg)
    if scoring_fp is None:
        reasons.append(NO_CLASSIFICATION_REASON)
    if chosen is None:
        reasons.append("no calibrator could be fitted: the calibration split has no human-reviewed labels")
    passed = not reasons

    run_id = new_id("eval")
    with db.tx() as c:
        c.execute(
            "INSERT INTO evaluation_runs (id, created_at, dataset, split, metrics, reliability, gate_passed, "
            "gate_reasons, config) VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, utcnow(), dataset,
             dumps({k: len(v) for k, v in splits.items()}),
             dumps(metrics),
             dumps(reliability_bins([i.confidence for i in test_items], [i.correct for i in test_items])),
             int(passed), dumps(reasons),
             dumps({"gold_fractions": list(GOLD_FRACTIONS), "cv_folds": CV_FOLDS, "scoring_fingerprint": scoring_fp,
                    "calibration": cal_cfg.model_dump(), "classification": policy.model_dump()})),
        )
        ids = {}
        for m, cal in fitted.items():
            ids[m] = cal.save(db, evaluation_run_id=run_id, active=passed and m == method)
        if not passed:
            deactivate_all(db)
        c.execute("UPDATE evaluation_runs SET config = json_set(config, '$.calibrator_ids', json(?)) WHERE id = ?",
                  (dumps(ids), run_id))
    db.audit("system", "evaluation_run", "evaluation_run", run_id,
             {"dataset": dataset, "n_test": len(splits["test"]), "gate_passed": passed,
              "method": method if chosen is not None else None})
    report(1.0, "evaluation finished")
    return run_id
