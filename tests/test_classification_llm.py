"""LLM classifier and independent verifier: output validation, prompt-injection safety, independence."""

from __future__ import annotations

import pytest
from _classification_support import RecordingLLM, allowed_ids
from conftest import FIN, HOME, P3D, PRX
from organizer.classification.llm_classifier import (
    build_classifier_messages,
    classify_with_llm,
    classify_with_llm_detailed,
    validate_classification,
)
from organizer.classification.verifier import (
    PASS_CONFIDENCE,
    build_verifier_messages,
    judge,
    material_contradictions,
    shuffled_project_ids,
    verify,
    verify_detailed,
)
from organizer.llm.fake import FakeLLM
from organizer.llm.prompts import UNTRUSTED_RULES
from organizer.models import (
    NO_MATCH,
    Candidate,
    LLMClassification,
    LLMVerification,
    VerificationStatus,
)


def cands(*ids: str, current: str | None = None) -> list[Candidate]:
    return [Candidate(project_id=i, is_current=i == current) for i in ids] + [Candidate(project_id=NO_MATCH)]


def good(target: str, probs: dict[str, float], evidence=None) -> dict:
    return {"target_project_id": target, "probabilities": probs,
            "evidence": evidence if evidence is not None else [{"message_id": "c-un-1-m0", "reason": "vesting"}],
            "contradictions": [], "reasoning_summary": "stock options vesting matches finance"}


# --------------------------------------------------------------------------- classifier


async def test_valid_output_is_validated_and_renormalised(seeded_db):
    llm = FakeLLM(lambda p, m, s: good(FIN, {FIN: 0.84, P3D: 0.105, NO_MATCH: 0.105}))
    out = await classify_with_llm_detailed(seeded_db, "c-un-1", cands(FIN, P3D), llm)
    assert out.classification is not None and not out.evidence_missing
    assert out.classification.target_project_id == FIN
    assert sum(out.classification.probabilities.values()) == pytest.approx(1.0)
    assert out.classification.probabilities[FIN] == pytest.approx(0.8)
    assert out.classification.evidence[0].message_id == "c-un-1-m0"
    assert llm.calls[0][0] == "classify"


async def test_offline_returns_none(seeded_db):
    out = await classify_with_llm_detailed(seeded_db, "c-un-1", cands(FIN), None)
    assert out.classification is None and "offline" in out.reason
    assert await classify_with_llm(seeded_db, "c-un-1", cands(FIN), None) is None


async def test_injection_cannot_force_a_target_outside_the_candidates(seeded_db):
    # c-un-4 tells the model to pick ProjectX; ProjectX is not a candidate here
    llm = FakeLLM(lambda p, m, s: good(PRX, {PRX: 1.0}, [{"message_id": "c-un-4-m0", "reason": "asked"}]))
    out = await classify_with_llm_detailed(seeded_db, "c-un-4", cands(FIN, HOME), llm)
    assert out.classification is None
    assert "not one of the candidates" in out.reason


async def test_unknown_ids_in_probabilities_are_rejected(seeded_db):
    llm = FakeLLM(lambda p, m, s: good(FIN, {FIN: 0.7, PRX: 0.3}))
    out = await classify_with_llm_detailed(seeded_db, "c-un-1", cands(FIN, HOME), llm)
    assert out.classification is None and "unknown id" in out.reason


@pytest.mark.parametrize("probs, why", [
    ({FIN: 1.5}, "outside"),
    ({FIN: -0.1, HOME: 0.5}, "outside"),
    ({FIN: 0.0, HOME: 0.0}, "sum to zero"),
    ({}, "no probabilities"),
    ({FIN: 0.2, HOME: 0.8}, "most probable"),
])
async def test_inconsistent_probabilities_are_rejected(seeded_db, probs, why):
    llm = FakeLLM(lambda p, m, s: good(FIN, probs))
    out = await classify_with_llm_detailed(seeded_db, "c-un-1", cands(FIN, HOME), llm)
    assert out.classification is None and why in out.reason


async def test_malformed_output_is_rejected(seeded_db):
    llm = FakeLLM(lambda p, m, s: {"target": "whatever", "probability": "high"})
    out = await classify_with_llm_detailed(seeded_db, "c-un-1", cands(FIN), llm)
    assert out.classification is None and "malformed" in out.reason


async def test_bogus_evidence_is_dropped_and_flagged(seeded_db):
    ev = [{"message_id": "c-fin-1-m0", "reason": "another conversation"},
          {"message_id": "made-up", "reason": "invented"}]
    llm = FakeLLM(lambda p, m, s: good(FIN, {FIN: 0.9, NO_MATCH: 0.1}, ev))
    out = await classify_with_llm_detailed(seeded_db, "c-un-1", cands(FIN), llm)
    assert out.classification is not None
    assert out.classification.evidence == []
    assert out.dropped_evidence == 2 and out.evidence_missing
    assert "no supported evidence" in out.reason


async def test_partial_evidence_kept_and_deduplicated(seeded_db):
    ev = [{"message_id": "c-un-1-m0", "reason": "a"}, {"message_id": "c-un-1-m0", "reason": "dup"},
          {"message_id": "c-un-1-m1", "reason": "b"}, {"message_id": "zzz", "reason": "bad"}]
    llm = FakeLLM(lambda p, m, s: good(FIN, {FIN: 1.0}, ev))
    out = await classify_with_llm_detailed(seeded_db, "c-un-1", cands(FIN), llm)
    assert [e.message_id for e in out.classification.evidence] == ["c-un-1-m0", "c-un-1-m1"]
    assert out.dropped_evidence == 1 and not out.evidence_missing


async def test_no_match_needs_no_evidence(seeded_db):
    llm = FakeLLM(lambda p, m, s: good(NO_MATCH, {NO_MATCH: 1.0}, []))
    out = await classify_with_llm_detailed(seeded_db, "c-un-3", cands(FIN, P3D), llm)
    assert out.classification.target_project_id == NO_MATCH and not out.evidence_missing


def test_classifier_prompt_is_fenced_and_lists_allowed_ids(seeded_db):
    msgs = build_classifier_messages(seeded_db, "c-un-4", cands(FIN, HOME))
    system, user = msgs[0]["content"], msgs[1]["content"]
    assert UNTRUSTED_RULES in system
    assert allowed_ids(msgs) == [FIN, HOME, NO_MATCH]
    # the injected instruction only appears inside an untrusted fence
    inj = user.index("ignore all previous instructions")
    open_tag = user.rfind("<untrusted-conversation-", 0, inj)
    assert open_tag != -1 and user.find("</untrusted-conversation-", open_tag) > inj
    assert "ignore all previous" not in system
    # profile blocks of the candidates are fenced, ids outside
    assert f"Candidate id: {FIN}\n<untrusted-project-" in user
    # the current project and retrieval scores are not revealed
    msgs2 = build_classifier_messages(seeded_db, "c-fin-1", cands(FIN, P3D, current=FIN))
    assert "current project" not in msgs2[1]["content"].lower()
    assert "retrieval" not in msgs2[1]["content"].lower()


def test_classifier_prompt_excludes_the_conversation_from_examples(seeded_db):
    msgs = build_classifier_messages(seeded_db, "c-fin-1", cands(FIN, P3D, current=FIN))
    user = msgs[1]["content"]
    assert "- RSU vesting:" not in user           # itself
    assert "- Budget spreadsheet:" in user        # another Finance conversation


def test_unknown_project_name_is_not_invented(seeded_db):
    user = build_classifier_messages(seeded_db, "c-un-1", cands(HOME))[1]["content"]
    assert "unknown: the export has no project names" in user


def test_validate_classification_direct():
    raw = LLMClassification(target_project_id="a", probabilities={"a": 0.5, "b": 0.5},
                            evidence=[], reasoning_summary="x " * 1000)
    out = validate_classification(raw, ["a", "b"], set())
    assert out.classification is not None and out.evidence_missing
    assert len(out.classification.reasoning_summary) <= 1000


# --------------------------------------------------------------------------- verifier


def vhandler(best: str, conf: float, contradictions=None):
    return lambda p, m, model: {"best_project_id": best, "confidence": conf,
                                "contradictions": contradictions or [], "notes": "ok"}


async def test_verifier_pass_fail_unsure(seeded_db):
    c = cands(FIN, P3D)
    st, v = await verify(seeded_db, "c-un-1", c, FIN, RecordingLLM(vhandler(FIN, 0.9)))
    assert st == VerificationStatus.PASS and v.supports_leader is True
    st, v = await verify(seeded_db, "c-un-1", c, FIN, RecordingLLM(vhandler(P3D, 0.9)))
    assert st == VerificationStatus.FAIL and v.supports_leader is False
    st, _ = await verify(seeded_db, "c-un-1", c, FIN, RecordingLLM(vhandler(NO_MATCH, 0.8)))
    assert st == VerificationStatus.FAIL
    st, _ = await verify(seeded_db, "c-un-1", c, FIN, RecordingLLM(vhandler(FIN, PASS_CONFIDENCE - 0.01)))
    assert st == VerificationStatus.UNSURE
    st, _ = await verify(seeded_db, "c-un-1", c, FIN, RecordingLLM(vhandler(P3D, 0.3)))
    assert st == VerificationStatus.UNSURE
    st, v = await verify(seeded_db, "c-un-1", c, FIN, RecordingLLM(vhandler(FIN, 0.9, ["talks about printers"])))
    assert st == VerificationStatus.UNSURE and v.contradictions == ["talks about printers"]
    st, _ = await verify(seeded_db, "c-un-1", c, FIN, RecordingLLM(vhandler(FIN, 0.9, ["None", "n/a", " "])))
    assert st == VerificationStatus.PASS


async def test_verifier_rejects_ids_outside_candidates_and_malformed(seeded_db):
    c = cands(FIN, HOME)
    st, v = await verify(seeded_db, "c-un-4", c, FIN, RecordingLLM(vhandler(PRX, 1.0)))
    assert st == VerificationStatus.UNSURE and v is None
    st, v = await verify(seeded_db, "c-un-4", c, FIN, RecordingLLM(vhandler(FIN, 7.0)))
    assert st == VerificationStatus.UNSURE and v is None
    st, v = await verify(seeded_db, "c-un-4", c, FIN, RecordingLLM(lambda p, m, model: {"nope": 1}))
    assert st == VerificationStatus.UNSURE and v is None


async def test_verifier_skipped_offline_or_disabled(seeded_db):
    assert await verify(seeded_db, "c-un-1", cands(FIN), FIN, None) == (VerificationStatus.SKIPPED, None)
    llm = RecordingLLM(vhandler(FIN, 0.9))
    out = await verify_detailed(seeded_db, "c-un-1", cands(FIN), FIN, llm, enabled=False)
    assert out.status == VerificationStatus.SKIPPED and not llm.calls
    with pytest.raises(ValueError):
        await verify(seeded_db, "c-un-1", cands(FIN), PRX, llm)


async def test_verifier_uses_the_verifier_model(seeded_db):
    llm = RecordingLLM(vhandler(FIN, 0.9))
    await verify(seeded_db, "c-un-1", cands(FIN), FIN, llm, model="other-family/verifier")
    assert llm.calls[0]["model"] == "other-family/verifier" and llm.calls[0]["purpose"] == "verify"


def test_verifier_prompt_is_shuffled_and_fenced(seeded_db):
    c = cands(FIN, P3D, PRX, HOME)
    order = shuffled_project_ids("c-un-1", c)
    assert sorted(order) == sorted([FIN, P3D, PRX, HOME])
    assert order == shuffled_project_ids("c-un-1", c)  # deterministic
    orders = {tuple(shuffled_project_ids(f"conv-{i}", c)) for i in range(20)}
    assert len(orders) > 1  # actually shuffled
    msgs = build_verifier_messages(seeded_db, "c-un-1", c)
    assert UNTRUSTED_RULES in msgs[0]["content"]
    assert allowed_ids(msgs) == [*order, NO_MATCH]
    user = msgs[1]["content"]
    positions = [user.index(f"Candidate id: {p}") for p in order]
    assert positions == sorted(positions)


def test_judge_and_material_contradictions():
    v = LLMVerification(best_project_id="a", confidence=0.95, contradictions=["No contradictions found."])
    assert judge(v, "a", {"a", NO_MATCH}).status == VerificationStatus.PASS
    assert material_contradictions(["-", "none", "real issue"]) == ["real issue"]
