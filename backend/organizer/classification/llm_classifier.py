"""LLM classification with structured output (spec §6 step 5).

The model sees the conversation analysis, the fenced, user-weighted transcript (with message ids) and each
candidate's profile (purpose, topics, exclusions, representative examples), and must return
`models.LLMClassification`. Its output is never trusted:

- ``target_project_id`` must be one of the candidate ids or NO_MATCH, else the output is rejected;
- ``probabilities`` keys must be a subset of the candidate ids; values must be finite and in 0..1; their sum must be
  within ``PROBABILITY_SUM_TOLERANCE`` of 1, else the output is rejected (a partial or low-mass answer is the model
  saying it is unsure, and scaling it up would turn that into confidence). Inside the tolerance only rounding is
  repaired: missing mass goes to NO_MATCH (never to a project), excess mass is scaled down. The target must be the
  most probable candidate;
- evidence must cite message ids of *this* conversation; other evidence is dropped. A project target left with no
  evidence is flagged ``evidence_missing`` (the pipeline then routes it to review at most).

Rejected output is never repaired into a move: the classifier returns None and the pipeline falls back to the
retrieval features alone. The current project is deliberately not revealed to the model (no anchoring on a weak
label), and neither are retrieval scores.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..llm.base import LLMClient, LLMError, Message
from ..llm.prompts import UNTRUSTED_RULES
from ..models import NO_MATCH, Candidate, Evidence, LLMClassification
from ..storage.db import Database
from . import _data
from ._prompting import candidate_ids, candidates_section, conversation_section

if TYPE_CHECKING:
    from .candidate_retrieval import RetrievalContext

log = logging.getLogger(__name__)

PURPOSE = "classify"
MAX_EVIDENCE = 10
MAX_CONTRADICTIONS = 10
_TIE_TOLERANCE = 1e-6
PROBABILITY_SUM_TOLERANCE = 0.1


@dataclass
class ClassifierOutcome:
    """Validated classification plus what validation did. `classification` is None when rejected/skipped."""

    classification: LLMClassification | None
    reason: str = ""                 # why it was rejected or skipped (no chat content)
    evidence_missing: bool = False   # project target without any supported evidence
    dropped_evidence: int = 0        # evidence items citing unknown message ids


def _system_prompt(ids: list[str]) -> str:
    return (
        "You organise a person's ChatGPT history. Decide which ONE of the candidate projects this conversation "
        f"belongs to, or {NO_MATCH} when none fits.\n"
        "Judge by the user's intent and the subject matter, weighting the user's own messages above the "
        "assistant's. Compare each project's purpose, topics, excluded topics and representative conversations; "
        "a match on an excluded topic counts against a project. Titles and keywords alone are not enough. "
        f"Prefer {NO_MATCH} over a weak or forced fit.\n\n"
        f"Allowed ids (use them exactly): {', '.join(ids)}\n\n"
        "Output fields:\n"
        "- target_project_id: one allowed id.\n"
        "- probabilities: object mapping allowed ids to probabilities in [0,1] that sum to 1; the target must "
        "have the highest probability.\n"
        "- evidence: list of {message_id, reason}; message_id must be an id shown in brackets in the transcript; "
        "reason is a short paraphrase (no personal data).\n"
        "- contradictions: short notes on anything that argues against the target.\n"
        "- reasoning_summary: at most two sentences.\n\n"
        + UNTRUSTED_RULES
    )


def build_classifier_messages(db: Database, conv_id: str, candidates: list[Candidate], *,
                              context: RetrievalContext | None = None) -> list[Message]:
    conv = _data.load_conversation(db, conv_id)
    if conv is None:
        raise LookupError(f"conversation {conv_id} not found")
    ids = candidate_ids(candidates)
    user = (
        conversation_section(db, conv)
        + "\n\nCandidate projects:\n\n"
        + candidates_section(db, conv_id, ids, context=context)
        + "\n\nReturn the JSON object now."
    )
    return [{"role": "system", "content": _system_prompt(ids)}, {"role": "user", "content": user}]


def validate_classification(raw: LLMClassification, allowed_ids: list[str] | set[str],
                            message_ids: set[str]) -> ClassifierOutcome:
    """Apply every output check; return the cleaned classification or a rejection reason."""
    allowed = set(allowed_ids) | {NO_MATCH}
    target = raw.target_project_id
    if target not in allowed:
        return ClassifierOutcome(None, "LLM output rejected: target is not one of the candidates")
    if not raw.probabilities:
        return ClassifierOutcome(None, "LLM output rejected: no probabilities")
    unknown = set(raw.probabilities) - allowed
    if unknown:
        return ClassifierOutcome(None, f"LLM output rejected: probabilities name {len(unknown)} unknown id(s)")
    for v in raw.probabilities.values():
        if not math.isfinite(v) or v < 0.0 or v > 1.0:
            return ClassifierOutcome(None, "LLM output rejected: probability outside [0, 1]")
    total = sum(raw.probabilities.values())
    if total <= 0.0:
        return ClassifierOutcome(None, "LLM output rejected: probabilities sum to zero")
    if abs(total - 1.0) > PROBABILITY_SUM_TOLERANCE:
        return ClassifierOutcome(None, f"LLM output rejected: probabilities sum to {total:.2f}, not 1")
    probs = {k: float(raw.probabilities.get(k, 0.0)) for k in sorted(allowed)}
    if total < 1.0:
        probs[NO_MATCH] += 1.0 - total  # unassigned mass means "none of these", never a project
    else:
        probs = {k: v / total for k, v in probs.items()}
    if probs[target] + _TIE_TOLERANCE < max(probs.values()):
        return ClassifierOutcome(None, "LLM output rejected: target is not the most probable candidate")

    kept: list[Evidence] = []
    seen: set[str] = set()
    dropped = 0
    for ev in raw.evidence:
        if ev.message_id not in message_ids:
            dropped += 1
            continue
        if ev.message_id in seen:
            continue
        seen.add(ev.message_id)
        kept.append(Evidence(message_id=ev.message_id, reason=" ".join(ev.reason.split())[:300]))
    kept = kept[:MAX_EVIDENCE]
    contradictions = [" ".join(c.split())[:300] for c in raw.contradictions if c and c.strip()][:MAX_CONTRADICTIONS]
    clean = LLMClassification(
        target_project_id=target,
        probabilities=probs,
        evidence=kept,
        contradictions=contradictions,
        reasoning_summary=" ".join(raw.reasoning_summary.split())[:1000],
    )
    missing = target != NO_MATCH and not kept
    reason = ""
    if dropped:
        reason = f"dropped {dropped} evidence item(s) citing message ids not in this conversation"
    if missing:
        reason = (reason + "; " if reason else "") + "no supported evidence for the LLM's target"
    return ClassifierOutcome(clean, reason, evidence_missing=missing, dropped_evidence=dropped)


async def classify_with_llm_detailed(
    db: Database,
    conv_id: str,
    candidates: list[Candidate],
    llm: LLMClient | None,
    *,
    context: RetrievalContext | None = None,
    model: str | None = None,
) -> ClassifierOutcome:
    """Classify one conversation with the LLM and validate the output (never raises on bad model output)."""
    if llm is None:
        return ClassifierOutcome(None, "offline mode: no LLM configured (heuristic scores only)")
    ids = candidate_ids(candidates)
    messages = build_classifier_messages(db, conv_id, candidates, context=context)
    try:
        raw = await llm.complete_json(messages, LLMClassification, purpose=PURPOSE, model=model,
                                      metadata={"conversation_id": conv_id, "candidates": len(ids)})
    except LLMError:
        log.warning("classifier output for %s failed validation or the call failed", conv_id)
        return ClassifierOutcome(None, "LLM output rejected: malformed or failed call")
    outcome = validate_classification(raw, ids, _data.message_ids(db, conv_id))
    if outcome.classification is None:
        log.warning("classifier output for %s rejected: %s", conv_id, outcome.reason)
    return outcome


async def classify_with_llm(
    db: Database,
    conv_id: str,
    candidates: list[Candidate],
    llm: LLMClient | None,
    *,
    context: RetrievalContext | None = None,
    model: str | None = None,
) -> LLMClassification | None:
    """Validated LLM classification, or None (offline, failed call, or rejected output)."""
    out = await classify_with_llm_detailed(db, conv_id, candidates, llm, context=context, model=model)
    return out.classification


__all__ = [
    "PURPOSE",
    "ClassifierOutcome",
    "build_classifier_messages",
    "classify_with_llm",
    "classify_with_llm_detailed",
    "validate_classification",
]
