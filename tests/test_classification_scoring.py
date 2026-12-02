from __future__ import annotations

import pytest
from organizer.classification.scoring import (
    DEFAULT_WEIGHTS,
    FEATURES,
    HEURISTIC_FEATURES,
    combine,
    heuristic_score,
    leader_and_runner_up,
    llm_share,
    no_match_score,
    project_score,
    validate_weights,
)
from organizer.models import NO_MATCH, Candidate


def _feats(**kw: float) -> dict[str, float]:
    return {f: kw.get(f, 0.0) for f in HEURISTIC_FEATURES}


def test_spec_weights():
    assert DEFAULT_WEIGHTS == {"semantic_alignment": 0.30, "intent_alignment": 0.25, "llm": 0.20,
                               "representative_similarity": 0.15, "unique_entities": 0.07,
                               "title_similarity": 0.03}
    assert sum(DEFAULT_WEIGHTS.values()) == pytest.approx(1.0)
    assert set(FEATURES) == set(DEFAULT_WEIGHTS)


def test_heuristic_renormalises_without_llm():
    assert heuristic_score(_feats(**dict.fromkeys(HEURISTIC_FEATURES, 1.0))) == pytest.approx(1.0)
    assert heuristic_score(_feats(semantic_alignment=1.0)) == pytest.approx(0.30 / 0.80)
    assert project_score(_feats(semantic_alignment=1.0), use_llm=False) == pytest.approx(0.375)


def test_llm_weight_applies_when_present():
    f = {**_feats(semantic_alignment=1.0), "llm": 1.0}
    assert project_score(f, use_llm=True) == pytest.approx(0.50)
    assert llm_share() == pytest.approx(0.20)


def test_out_of_range_features_are_clamped():
    assert heuristic_score({"semantic_alignment": 7.0, "intent_alignment": -3.0}) == pytest.approx(0.375)
    assert heuristic_score({"semantic_alignment": float("nan")}) == 0.0


def test_no_match_score():
    assert no_match_score(0.8, None) == pytest.approx(0.2)
    assert no_match_score(0.8, 1.0) == pytest.approx(0.8 * 0.2 + 0.2 * 1.0)
    assert no_match_score(0.0, 0.0) == pytest.approx(0.8)


def test_custom_weights_and_validation():
    w = validate_weights({"title_similarity": 0.5})
    assert w["title_similarity"] == 0.5 and w["semantic_alignment"] == 0.30
    with pytest.raises(ValueError):
        validate_weights({"bogus": 1.0})
    with pytest.raises(ValueError):
        validate_weights({"semantic_alignment": -1.0})
    with pytest.raises(ValueError):
        validate_weights(dict.fromkeys(HEURISTIC_FEATURES, 0.0))
    only_title = {**dict.fromkeys(HEURISTIC_FEATURES, 0.0), "title_similarity": 1.0}
    assert heuristic_score(_feats(title_similarity=0.4), only_title) == pytest.approx(0.4)


def test_combine_offline_and_with_llm():
    cands = [
        Candidate(project_id="a", features=_feats(semantic_alignment=0.9, intent_alignment=0.9)),
        Candidate(project_id="b", features=_feats(semantic_alignment=0.2)),
        Candidate(project_id=NO_MATCH),
    ]
    off = combine(cands)
    assert off[0].project_id == "a"
    assert all(c.llm_probability is None and "llm" not in c.features for c in off)
    nm = next(c for c in off if c.project_id == NO_MATCH)
    a = next(c for c in off if c.project_id == "a")
    assert nm.combined_score == pytest.approx(1 - a.combined_score)

    on = combine(cands, {"a": 0.1, "b": 0.0, NO_MATCH: 0.9})
    a2 = next(c for c in on if c.project_id == "a")
    assert a2.features["llm"] == pytest.approx(0.1) and a2.llm_probability == pytest.approx(0.1)
    assert a2.combined_score < a.combined_score
    # inputs untouched
    assert "llm" not in cands[0].features and cands[0].combined_score == 0.0


def test_combine_is_deterministic_on_ties():
    cands = [Candidate(project_id=p, features=_feats(semantic_alignment=0.5)) for p in ("z", "a", "m")]
    assert [c.project_id for c in combine(cands)] == ["a", "m", "z"]


def test_leader_and_runner_up():
    ranked = combine([
        Candidate(project_id="a", features=_feats(semantic_alignment=0.1)),
        Candidate(project_id=NO_MATCH),
    ])
    leader, runner = leader_and_runner_up(ranked)
    assert leader.project_id == NO_MATCH and runner.project_id == "a"
    leader, runner = leader_and_runner_up(ranked, allow_no_match=False)
    assert leader.project_id == "a" and runner is None
    assert leader_and_runner_up([]) == (None, None)
