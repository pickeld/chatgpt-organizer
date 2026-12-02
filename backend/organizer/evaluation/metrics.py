"""Evaluation metrics (spec §17).

Definitions (benchmark population = the held-out test labels that have a classification result):

- ``ece``: expected calibration error over 10 equal-width confidence bins, ``sum(n_b / N * |acc_b - conf_b|)``;
- ``brier``: mean squared error between confidence and correctness;
- ``precision_auto``: correct automatic moves / automatic moves, with a 95% Wilson interval. An automatic move is
  a held-out item the policy would auto-move if every world-state check passed (``policy_engine.eligible`` with a
  permissive state, and not already in a project, as the policy engine requires); "correct" means the label equals
  the target;
- ``coverage``: automatic moves / all held-out items (``coverage_of_needed_moves``: correct automatic moves /
  items whose label is a project different from the current one);
- ``top1/3/5``: share of items whose labelled answer (a project or NO_MATCH) is among the first k candidates;
- ``abstention_rate``: share where the system proposes nothing (leader NO_MATCH or confidence below the review
  threshold);
- ``false_positive_rate``: share of items that should NOT move (label NO_MATCH or equal to the current project)
  that would be auto-moved;
- ``per_project``: tp/fp/fn of the top-1 prediction per project id (NO_MATCH included);
- ``by_language``: the main metrics per conversation language.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ..config import ClassificationCfg
from ..execution.policy_engine import eligible
from ..models import NO_MATCH, ClassificationResult, PolicyState, VerificationStatus

N_BINS = 10


@dataclass
class EvalItem:
    """One labelled conversation with its latest classification result, ready to score."""

    conversation_id: str
    label: str | None                    # labelled project id; None = NO_MATCH
    predicted: str | None                # result target; None = NO_MATCH
    current_project_id: str | None
    raw_score: float
    confidence: float                    # calibrated (or raw when evaluating an uncalibrated basis)
    runner_up_confidence: float | None
    verification_status: VerificationStatus
    ranking: list[str] = field(default_factory=list)   # candidate ids best first (NO_MATCH as "NO_MATCH")
    language: str = "unknown"

    @property
    def correct(self) -> bool:
        return self.predicted == self.label


def _bins(n_bins: int) -> np.ndarray:
    return np.linspace(0.0, 1.0, n_bins + 1)


def _bin_index(conf: np.ndarray, n_bins: int) -> np.ndarray:
    return np.clip((conf * n_bins).astype(int), 0, n_bins - 1)


def ece(confidences: Sequence[float], correct: Sequence[bool], *, n_bins: int = N_BINS) -> float | None:
    c = np.asarray(confidences, dtype=np.float64)
    y = np.asarray(correct, dtype=np.float64)
    if c.size == 0:
        return None
    idx = _bin_index(c, n_bins)
    total = 0.0
    for b in range(n_bins):
        m = idx == b
        if m.any():
            total += m.sum() / c.size * abs(float(y[m].mean()) - float(c[m].mean()))
    return float(total)


def brier(confidences: Sequence[float], correct: Sequence[bool]) -> float | None:
    c = np.asarray(confidences, dtype=np.float64)
    if c.size == 0:
        return None
    return float(np.mean((c - np.asarray(correct, dtype=np.float64)) ** 2))


def reliability_bins(confidences: Sequence[float], correct: Sequence[bool], *, n_bins: int = N_BINS
                     ) -> list[dict[str, Any]]:
    c = np.asarray(confidences, dtype=np.float64)
    y = np.asarray(correct, dtype=np.float64)
    edges = _bins(n_bins)
    idx = _bin_index(c, n_bins) if c.size else np.zeros(0, dtype=int)
    out = []
    for b in range(n_bins):
        m = idx == b
        n = int(m.sum())
        out.append({
            "lo": round(float(edges[b]), 4),
            "hi": round(float(edges[b + 1]), 4),
            "mean_confidence": float(c[m].mean()) if n else None,
            "accuracy": float(y[m].mean()) if n else None,
            "count": n,
        })
    return out


def wilson_interval(successes: int, n: int, *, z: float = 1.96) -> tuple[float, float] | None:
    """95% Wilson score interval for a proportion; None when n == 0."""
    if n <= 0:
        return None
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def topk_recall(items: Sequence[EvalItem], k: int) -> float | None:
    if not items:
        return None
    hits = sum(1 for it in items if (it.label or NO_MATCH) in it.ranking[:k])
    return hits / len(items)


def would_auto_move(item: EvalItem, policy: ClassificationCfg) -> bool:
    """Would the policy auto-move this item if every world-state fact checked out? (model-side gates only)"""
    if item.predicted is None or item.current_project_id is not None:
        return False
    result = ClassificationResult(
        conversation_id=item.conversation_id,
        current_project_id=item.current_project_id,
        target_project_id=item.predicted,
        raw_score=item.raw_score,
        calibrated_confidence=item.confidence,
        runner_up_confidence=item.runner_up_confidence,
        verification_status=item.verification_status,
        content_hash="",
    )
    state = PolicyState(target_exists=True, target_active=True, target_shared=False, permissions_verified=True,
                        privacy_verified=True, source_unchanged=True, already_applied=False)
    return eligible(result, state, policy)


def per_project_confusion(items: Sequence[EvalItem]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = defaultdict(lambda: {"tp": 0, "fp": 0, "fn": 0})
    for it in items:
        gold, pred = it.label or NO_MATCH, it.predicted or NO_MATCH
        if gold == pred:
            out[gold]["tp"] += 1
        else:
            out[pred]["fp"] += 1
            out[gold]["fn"] += 1
    return {k: dict(v) for k, v in sorted(out.items())}


def _core(items: Sequence[EvalItem], policy: ClassificationCfg) -> dict[str, Any]:
    conf = [it.confidence for it in items]
    corr = [it.correct for it in items]
    auto = [it for it in items if would_auto_move(it, policy)]
    auto_ok = sum(1 for it in auto if it.correct)
    ci = wilson_interval(auto_ok, len(auto))
    return {
        "n": len(items),
        "accuracy": (sum(corr) / len(items)) if items else None,
        "ece": ece(conf, corr),
        "brier": brier(conf, corr),
        "top1": topk_recall(items, 1),
        "n_auto": len(auto),
        "n_auto_correct": auto_ok,
        "precision_auto": (auto_ok / len(auto)) if auto else None,
        "precision_auto_ci": list(ci) if ci else None,
    }


def compute_metrics(items: Sequence[EvalItem], policy: ClassificationCfg) -> dict[str, Any]:
    """All held-out metrics in the API's `EvalRun.metrics` shape (plus sample counts)."""
    core = _core(items, policy)
    n = len(items)
    auto = [it for it in items if would_auto_move(it, policy)]
    needs_move = [it for it in items if it.label is not None and it.label != it.current_project_id]
    should_stay = [it for it in items if it.label is None or it.label == it.current_project_id]
    abstain = [it for it in items if it.predicted is None or it.confidence < policy.review_threshold]
    by_lang: dict[str, list[EvalItem]] = defaultdict(list)
    for it in items:
        by_lang[it.language or "unknown"].append(it)
    return {
        **core,
        "coverage": (len(auto) / n) if n else None,
        "coverage_of_needed_moves": (
            sum(1 for it in auto if it.correct and it.label != it.current_project_id) / len(needs_move)
            if needs_move else None
        ),
        "top3": topk_recall(items, 3),
        "top5": topk_recall(items, 5),
        "abstention_rate": (len(abstain) / n) if n else None,
        "false_positive_rate": (
            sum(1 for it in should_stay if would_auto_move(it, policy)) / len(should_stay) if should_stay else None
        ),
        "per_project": per_project_confusion(items),
        "by_language": {lang: _core(group, policy) for lang, group in sorted(by_lang.items())},
        "positives": sum(1 for it in items if it.correct),
    }
