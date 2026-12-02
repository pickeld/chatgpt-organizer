"""Evaluation metrics and grouped splits."""

from __future__ import annotations

import pytest
from organizer.config import ClassificationCfg
from organizer.evaluation.metrics import (
    EvalItem,
    brier,
    compute_metrics,
    ece,
    per_project_confusion,
    reliability_bins,
    topk_recall,
    wilson_interval,
    would_auto_move,
)
from organizer.evaluation.splits import SPLITS, group_split, split_of, unit_hash
from organizer.models import NO_MATCH, VerificationStatus

POLICY = ClassificationCfg()


def item(label, predicted, conf, *, current=None, runner=0.0, ver=VerificationStatus.PASS, ranking=None,
         lang="en", cid="c"):
    return EvalItem(conversation_id=cid, label=label, predicted=predicted, current_project_id=current,
                    raw_score=conf, confidence=conf, runner_up_confidence=runner, verification_status=ver,
                    ranking=ranking or [predicted or NO_MATCH], language=lang)


def test_ece_known_values():
    assert ece([0.9] * 10, [True] * 9 + [False]) == pytest.approx(0.0)
    assert ece([1.0, 1.0], [True, False]) == pytest.approx(0.5)
    # two bins: 0.25 (acc 0) and 0.85 (acc 1) -> 0.5 * 0.25 + 0.5 * 0.15
    assert ece([0.25, 0.85], [False, True]) == pytest.approx(0.2)
    assert ece([], []) is None


def test_brier_known_values():
    assert brier([1.0, 0.0], [True, False]) == pytest.approx(0.0)
    assert brier([0.8, 0.3], [True, False]) == pytest.approx((0.04 + 0.09) / 2)
    assert brier([], []) is None


def test_reliability_bins():
    bins = reliability_bins([0.05, 0.15, 0.95, 1.0], [False, True, True, True])
    assert len(bins) == 10 and sum(b["count"] for b in bins) == 4
    assert bins[0] == {"lo": 0.0, "hi": 0.1, "mean_confidence": 0.05, "accuracy": 0.0, "count": 1}
    assert bins[9]["count"] == 2 and bins[9]["accuracy"] == 1.0
    assert bins[5]["mean_confidence"] is None and bins[5]["count"] == 0


def test_wilson_interval():
    lo, hi = wilson_interval(8, 10)
    assert lo == pytest.approx(0.4902, abs=1e-3) and hi == pytest.approx(0.9433, abs=1e-3)
    lo, hi = wilson_interval(10, 10)
    assert hi == 1.0 and lo == pytest.approx(0.7225, abs=1e-3)
    assert wilson_interval(0, 0) is None


def test_topk_and_confusion():
    items = [item("a", "a", 0.9, ranking=["a", "b"]), item("b", "a", 0.6, ranking=["a", "c", "b"]),
             item(None, "a", 0.5, ranking=["a", NO_MATCH])]
    assert topk_recall(items, 1) == pytest.approx(1 / 3)
    assert topk_recall(items, 3) == pytest.approx(1.0)
    assert topk_recall([], 1) is None
    conf = per_project_confusion(items)
    assert conf["a"] == {"tp": 1, "fp": 2, "fn": 0}
    assert conf["b"] == {"tp": 0, "fp": 0, "fn": 1}
    assert conf[NO_MATCH] == {"tp": 0, "fp": 0, "fn": 1}


def test_would_auto_move_follows_policy_gates():
    assert would_auto_move(item("a", "a", 0.95), POLICY)
    assert not would_auto_move(item("a", "a", 0.85), POLICY)                     # below 0.90
    assert not would_auto_move(item("a", "a", 0.95, runner=0.85), POLICY)        # margin
    assert not would_auto_move(item("a", "a", 0.95, ver=VerificationStatus.UNSURE), POLICY)
    assert not would_auto_move(item("a", "a", 0.95, current="b"), POLICY)        # in a project: review
    assert not would_auto_move(item(None, None, 0.99), POLICY)                   # NO_MATCH


def test_compute_metrics():
    items = [
        item("a", "a", 0.95, lang="he", cid="1"),
        item("a", "a", 0.97, lang="en", cid="2"),
        item("b", "a", 0.96, lang="en", cid="3"),          # wrong auto-move
        item(None, None, 0.80, lang="en", cid="4"),        # correct NO_MATCH, abstains
        item("a", "a", 0.60, current="a", lang="mixed", cid="5"),  # already there, abstains
    ]
    m = compute_metrics(items, POLICY)
    assert m["n"] == 5 and m["n_auto"] == 3 and m["n_auto_correct"] == 2
    assert m["precision_auto"] == pytest.approx(2 / 3)
    lo, hi = m["precision_auto_ci"]
    assert lo < 2 / 3 < hi
    assert m["coverage"] == pytest.approx(3 / 5)
    assert m["coverage_of_needed_moves"] == pytest.approx(2 / 3)
    assert m["abstention_rate"] == pytest.approx(2 / 5)
    assert m["false_positive_rate"] == pytest.approx(0.0)
    assert m["top1"] == pytest.approx(4 / 5)
    assert set(m["by_language"]) == {"he", "en", "mixed"}
    assert m["by_language"]["en"]["n"] == 3
    assert m["per_project"]["a"]["fp"] == 1
    empty = compute_metrics([], POLICY)
    assert empty["n"] == 0 and empty["ece"] is None and empty["precision_auto"] is None


def test_false_positive_rate_counts_moves_that_should_stay():
    items = [item(None, "a", 0.99, cid="1"), item(None, None, 0.9, cid="2")]
    assert compute_metrics(items, POLICY)["false_positive_rate"] == pytest.approx(0.5)


# --------------------------------------------------------------------------- splits


def test_split_is_deterministic_and_grouped():
    rows = [(f"c{i}", f"g{i // 3}") for i in range(300)]
    a = group_split(rows, key=lambda r: r[1])
    b = group_split(list(reversed(rows)), key=lambda r: r[1])
    assert {s: sorted(v) for s, v in a.items()} == {s: sorted(v) for s, v in b.items()}
    where = {}
    for s, members in a.items():
        for cid, g in members:
            assert where.setdefault(g, s) == s  # whole group in one split
    assert set(a) == set(SPLITS)
    sizes = {s: len(v) for s, v in a.items()}
    assert 30 <= sizes["train"] <= 90 and 80 <= sizes["calibration"] <= 160 and 80 <= sizes["test"] <= 160


def test_split_fractions():
    keys = [f"k{i}" for i in range(500)]
    assert {split_of(k, (0.0, 0.5, 0.5)) for k in keys} == {"calibration", "test"}
    assert {split_of(k, (1.0, 0.0, 0.0)) for k in keys} == {"train"}
    assert 0.0 <= unit_hash("x") < 1.0 and unit_hash("x") != unit_hash("x", salt="other")
    with pytest.raises(ValueError):
        split_of("x", (0.5, 0.5, 0.5))
    with pytest.raises(ValueError):
        split_of("x", (-0.1, 0.6, 0.5))
