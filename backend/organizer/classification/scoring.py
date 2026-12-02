"""Feature fusion (spec §6 "Initial scoring features").

IMPORTANT: every number produced here is an **uncalibrated score**, not a probability. A combined score of 0.9
does not mean "90% likely to be correct". Only `confidence_calibrator.Calibrator`, trained on human-reviewed
labels and validated by the release gate (`evaluation.gate`), turns a raw score into a calibrated confidence.

Weights follow the spec table and are configurable:

| feature                     | weight |
|-----------------------------|-------:|
| semantic_alignment          | 0.30   |
| intent_alignment            | 0.25   |
| llm                         | 0.20   |
| representative_similarity   | 0.15   |
| unique_entities             | 0.07   |
| title_similarity            | 0.03   |

Without an LLM (offline mode, or rejected LLM output) the `llm` weight is dropped and the others renormalised.

NO_MATCH has no project features. Its score mirrors the project formula: the heuristic part is
``1 - best heuristic project score`` and the LLM part is the LLM's probability of NO_MATCH, mixed with the same
LLM weight. So a conversation that resembles no project gets a high NO_MATCH score, and a strong project match
pushes NO_MATCH down.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ..models import NO_MATCH, Candidate

FEATURES: tuple[str, ...] = (
    "semantic_alignment",
    "intent_alignment",
    "llm",
    "representative_similarity",
    "unique_entities",
    "title_similarity",
)
HEURISTIC_FEATURES: tuple[str, ...] = tuple(f for f in FEATURES if f != "llm")

DEFAULT_WEIGHTS: dict[str, float] = {
    "semantic_alignment": 0.30,
    "intent_alignment": 0.25,
    "llm": 0.20,
    "representative_similarity": 0.15,
    "unique_entities": 0.07,
    "title_similarity": 0.03,
}


def _clamp(v: float) -> float:
    return 0.0 if v != v else max(0.0, min(1.0, float(v)))  # NaN -> 0


def validate_weights(weights: Mapping[str, float]) -> dict[str, float]:
    """Return a full, non-negative weight table (missing features get the default)."""
    out = dict(DEFAULT_WEIGHTS)
    for k, v in weights.items():
        if k not in DEFAULT_WEIGHTS:
            raise ValueError(f"unknown scoring feature {k!r}")
        if not (v >= 0):
            raise ValueError(f"weight for {k!r} must be >= 0")
        out[k] = float(v)
    if sum(out[f] for f in HEURISTIC_FEATURES) <= 0:
        raise ValueError("at least one non-LLM feature needs a positive weight")
    return out


def heuristic_score(features: Mapping[str, float], weights: Mapping[str, float] | None = None) -> float:
    """Weighted mean of the non-LLM features (weights renormalised without `llm`). Uncalibrated, 0..1."""
    w = validate_weights(weights or {})
    total = sum(w[f] for f in HEURISTIC_FEATURES)
    return _clamp(sum(w[f] * _clamp(features.get(f, 0.0)) for f in HEURISTIC_FEATURES) / total)


def project_score(features: Mapping[str, float], weights: Mapping[str, float] | None = None, *,
                  use_llm: bool) -> float:
    """Combined score of one project candidate. With `use_llm`, `features['llm']` must be set."""
    w = validate_weights(weights or {})
    if not use_llm:
        return heuristic_score(features, w)
    total = sum(w.values())
    return _clamp(sum(w[f] * _clamp(features.get(f, 0.0)) for f in FEATURES) / total)


def llm_share(weights: Mapping[str, float] | None = None) -> float:
    w = validate_weights(weights or {})
    return w["llm"] / sum(w.values())


def no_match_score(best_heuristic: float, llm_no_match: float | None,
                   weights: Mapping[str, float] | None = None) -> float:
    """Score of the NO_MATCH candidate (see module docstring). Uncalibrated."""
    heur = 1.0 - _clamp(best_heuristic)
    if llm_no_match is None:
        return _clamp(heur)
    s = llm_share(weights)
    return _clamp((1.0 - s) * heur + s * _clamp(llm_no_match))


def combine(
    candidates: Sequence[Candidate],
    llm_probabilities: Mapping[str, float] | None = None,
    *,
    weights: Mapping[str, float] | None = None,
) -> list[Candidate]:
    """Fill `combined_score` (and `llm_probability` / `features['llm']`) and sort best first.

    `llm_probabilities` maps candidate ids (incl. NO_MATCH) to validated, renormalised LLM probabilities;
    None means offline / rejected LLM output, and the LLM weight is dropped. Input candidates are not mutated.
    Ties are broken by id so the order is deterministic.
    """
    use_llm = llm_probabilities is not None
    projects = [c for c in candidates if c.project_id != NO_MATCH]
    best_heur = max((heuristic_score(c.features, weights) for c in projects), default=0.0)
    out: list[Candidate] = []
    for c in candidates:
        feats = {k: v for k, v in c.features.items() if k != "llm"}
        p = _clamp(llm_probabilities.get(c.project_id, 0.0)) if llm_probabilities is not None else None
        if c.project_id == NO_MATCH:
            score = no_match_score(best_heur, p, weights)
        else:
            if p is not None:
                feats["llm"] = p
            score = project_score(feats, weights, use_llm=use_llm)
        out.append(c.model_copy(update={"features": feats, "llm_probability": p, "combined_score": score}))
    out.sort(key=lambda c: (-c.combined_score, c.project_id == NO_MATCH, c.project_id))
    return out


def leader_and_runner_up(
    ranked: Sequence[Candidate], *, allow_no_match: bool = True
) -> tuple[Candidate | None, Candidate | None]:
    """Best and second-best candidates of an already ranked list. With `allow_no_match=False` NO_MATCH can
    neither lead nor be the runner-up (projects only)."""
    pool = [c for c in ranked if allow_no_match or c.project_id != NO_MATCH]
    leader = pool[0] if pool else None
    runner = pool[1] if len(pool) > 1 else None
    return leader, runner
