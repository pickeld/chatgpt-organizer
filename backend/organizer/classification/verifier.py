"""Independent verification of the leading candidate (spec §6 step 6).

A separate model call (the configured *verifier* model, ideally another model family) sees the conversation and
the candidate profiles in a shuffled order and picks its own best candidate. It never sees the classifier's
choice, probabilities, reasoning, retrieval scores or the current project, so agreement is real evidence.

Outcome against the pipeline's leader:

- PASS: the verifier picks the leader with confidence >= 0.6 and reports no material contradictions;
- FAIL: it confidently (>= 0.6) picks a different candidate (or NO_MATCH);
- UNSURE: anything else, including malformed output or ids outside the candidate set;
- SKIPPED: no LLM configured, or verification disabled.
"""

from __future__ import annotations

import hashlib
import logging
import math
import random
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..llm.base import LLMClient, LLMError, Message
from ..llm.prompts import UNTRUSTED_RULES
from ..models import NO_MATCH, Candidate, LLMVerification, VerificationStatus
from ..storage.db import Database
from . import _data
from ._prompting import candidate_ids, candidates_section, conversation_section

if TYPE_CHECKING:
    from .candidate_retrieval import RetrievalContext

log = logging.getLogger(__name__)

PURPOSE = "verify"
PASS_CONFIDENCE = 0.6
_EMPTY_NOTE = re.compile(r"^\s*(none|n/?a|nil|-+|no contradictions?( found)?|no issues?|nothing)\s*\.?\s*$", re.I)


@dataclass
class VerificationOutcome:
    status: VerificationStatus
    verification: LLMVerification | None
    notes: str = ""


def material_contradictions(items: list[str]) -> list[str]:
    """Contradictions that actually say something ("none", "n/a" and blanks are not material)."""
    return [" ".join(c.split())[:300] for c in items if c and c.strip() and not _EMPTY_NOTE.match(c)]


def shuffled_project_ids(conv_id: str, candidates: list[Candidate], *, seed: str | None = None) -> list[str]:
    """Candidate projects in a deterministic per-conversation pseudo-random order (NO_MATCH excluded)."""
    ids = sorted(c.project_id for c in candidates if c.project_id != NO_MATCH)
    digest = hashlib.sha256(f"verify:{seed or ''}:{conv_id}".encode()).digest()
    random.Random(int.from_bytes(digest[:8], "big")).shuffle(ids)
    return ids


def _system_prompt(ids: list[str]) -> str:
    return (
        "You independently check where a ChatGPT conversation belongs. Read the conversation and the candidate "
        f"projects, then pick the ONE best candidate, or {NO_MATCH} if none fits.\n"
        "Judge by the user's intent and subject matter; respect each project's excluded topics; titles and "
        "keywords alone are not enough.\n\n"
        f"Allowed ids (use them exactly): {', '.join(ids)}\n\n"
        "Output fields:\n"
        "- best_project_id: one allowed id.\n"
        "- confidence: your confidence in [0,1] that best_project_id is right.\n"
        "- contradictions: concrete things in the conversation that conflict with your pick (empty list if "
        "none).\n"
        "- notes: one short sentence.\n\n"
        + UNTRUSTED_RULES
    )


def build_verifier_messages(db: Database, conv_id: str, candidates: list[Candidate], *,
                            context: RetrievalContext | None = None, seed: str | None = None) -> list[Message]:
    """The verifier prompt. Contains no classifier output by construction (it never receives any)."""
    conv = _data.load_conversation(db, conv_id)
    if conv is None:
        raise LookupError(f"conversation {conv_id} not found")
    order = shuffled_project_ids(conv_id, candidates, seed=seed)
    ids = [*order, NO_MATCH]
    user = (
        conversation_section(db, conv)
        + "\n\nCandidate projects (in no particular order):\n\n"
        + candidates_section(db, conv_id, ids, context=context)
        + "\n\nReturn the JSON object now."
    )
    return [{"role": "system", "content": _system_prompt(ids)}, {"role": "user", "content": user}]


def judge(verification: LLMVerification, leader_id: str, allowed_ids: set[str]) -> VerificationOutcome:
    """Turn a (validated) verifier answer into PASS / FAIL / UNSURE relative to the leader."""
    if verification.best_project_id not in allowed_ids:
        return VerificationOutcome(VerificationStatus.UNSURE, None, "verifier output rejected: unknown id")
    conf = verification.confidence
    if not math.isfinite(conf) or conf < 0.0 or conf > 1.0:
        return VerificationOutcome(VerificationStatus.UNSURE, None, "verifier output rejected: bad confidence")
    contradictions = material_contradictions(verification.contradictions)
    supports = verification.best_project_id == leader_id
    clean = verification.model_copy(update={
        "supports_leader": supports,
        "contradictions": contradictions,
        "notes": " ".join(verification.notes.split())[:500],
    })
    if supports and conf >= PASS_CONFIDENCE and not contradictions:
        return VerificationOutcome(VerificationStatus.PASS, clean, f"verifier agrees ({conf:.2f})")
    if not supports and conf >= PASS_CONFIDENCE:
        return VerificationOutcome(VerificationStatus.FAIL, clean,
                                   f"verifier prefers {verification.best_project_id} ({conf:.2f})")
    why = "contradictions reported" if supports and contradictions else f"low confidence ({conf:.2f})"
    return VerificationOutcome(VerificationStatus.UNSURE, clean, f"verifier unsure: {why}")


async def verify_detailed(
    db: Database,
    conv_id: str,
    candidates: list[Candidate],
    leader_id: str,
    llm: LLMClient | None,
    *,
    model: str | None = None,
    enabled: bool = True,
    context: RetrievalContext | None = None,
    seed: str | None = None,
) -> VerificationOutcome:
    if llm is None:
        return VerificationOutcome(VerificationStatus.SKIPPED, None, "offline mode: no verifier model")
    if not enabled:
        return VerificationOutcome(VerificationStatus.SKIPPED, None, "independent verification disabled")
    ids = set(candidate_ids(candidates))
    if leader_id not in ids:
        raise ValueError("leader is not one of the candidates")
    messages = build_verifier_messages(db, conv_id, candidates, context=context, seed=seed)
    try:
        raw = await llm.complete_json(messages, LLMVerification, purpose=PURPOSE, model=model,
                                      metadata={"conversation_id": conv_id, "candidates": len(ids)})
    except LLMError:
        log.warning("verifier output for %s failed validation or the call failed", conv_id)
        return VerificationOutcome(VerificationStatus.UNSURE, None, "verifier output rejected: malformed")
    return judge(raw, leader_id, ids)


async def verify(
    db: Database,
    conv_id: str,
    candidates: list[Candidate],
    leader_id: str,
    llm: LLMClient | None,
    *,
    model: str | None = None,
    enabled: bool = True,
    context: RetrievalContext | None = None,
) -> tuple[VerificationStatus, LLMVerification | None]:
    """Independent verification of `leader_id` (a candidate id or NO_MATCH). Pass the settings' verifier model
    as `model`. Returns (status, validated verifier answer or None)."""
    out = await verify_detailed(db, conv_id, candidates, leader_id, llm, model=model, enabled=enabled,
                                context=context)
    return out.status, out.verification
