"""End-to-end classification pipeline: offline, with a fake LLM, gate closed / open, incremental runs."""

from __future__ import annotations

import json

import pytest
from _classification_support import (
    R_PRN,
    RecordingLLM,
    allowed_ids,
    conversation_of,
    open_gate,
    oracle_handler,
    seed_rich,
    set_all_private,
)
from conftest import PRX
from organizer.classification.pipeline import (
    ERROR_NOTE,
    classify_conversations,
    run_classification,
)
from organizer.classification.results import latest_result
from organizer.llm.embeddings import HashingEmbedder
from organizer.models import NO_MATCH, Decision, VerificationStatus
from organizer.storage.db import dumps, new_id, utcnow
from organizer.storage.repo import insert_simple_conversation


@pytest.fixture
def rich(db):
    truth = seed_rich(db)
    return db, truth


def _run_stats(db, run_id):
    row = db.one("SELECT * FROM classification_runs WHERE id = ?", (run_id,))
    return row["status"], json.loads(row["stats"])


def _latest_count(db, cid):
    return db.scalar("SELECT COUNT(*) FROM classification_results WHERE conversation_id = ? AND is_latest = 1",
                     (cid,))


def test_offline_end_to_end(seeded_db, settings):
    progress: list[tuple[float, str]] = []
    run_id = run_classification(seeded_db, settings, None, HashingEmbedder(), progress=lambda f, m: progress.append((f, m)))
    status, stats = _run_stats(seeded_db, run_id)
    assert status == "succeeded" and stats["mode"] == "heuristic"
    n = seeded_db.scalar("SELECT COUNT(*) FROM conversations")
    assert stats["classified"] == n and stats["errors"] == 0
    for (cid,) in seeded_db.query("SELECT id FROM conversations"):
        assert _latest_count(seeded_db, cid) == 1
        r = latest_result(seeded_db, cid)
        assert r.calibrated_confidence is None and r.calibrator_id is None
        assert r.verification_status == VerificationStatus.SKIPPED
        assert r.decision != Decision.AUTO_MOVE
        assert r.model_version.startswith("heuristic")
        assert r.reasoning_summary.startswith("heuristic")
        assert r.candidates[-1].project_id == NO_MATCH or NO_MATCH in [c.project_id for c in r.candidates]
        assert 0.0 <= r.raw_score <= 1.0
    assert progress[-1][0] == 1.0 and all(0.0 <= f <= 1.0 for f, _ in progress)
    assert seeded_db.scalar("SELECT COUNT(*) FROM audit_log WHERE action = 'classify'") == 1


def test_offline_rich_scenario_decisions(rich, settings):
    db, truth = rich
    run_classification(db, settings, None, HashingEmbedder())
    for cid, expected in truth.items():
        r = latest_result(db, cid)
        if expected == NO_MATCH:
            assert r.decision == Decision.NO_MATCH and r.target_project_id is None
        else:
            assert r.target_project_id == expected
            assert r.decision in (Decision.REVIEW, Decision.NO_CHANGE)
            assert any("calibration not validated" in x for x in r.decision_reasons)


async def test_gate_closed_never_auto_moves_even_when_everything_agrees(rich, settings):
    db, truth = rich
    set_all_private(db)
    llm = RecordingLLM(oracle_handler(truth))
    await classify_conversations(db, settings, llm, HashingEmbedder())
    decisions = [r[0] for r in db.query("SELECT decision FROM classification_results WHERE is_latest = 1")]
    assert Decision.AUTO_MOVE.value not in decisions
    r = latest_result(db, "u-prn")
    assert r.target_project_id == R_PRN and r.verification_status == VerificationStatus.PASS
    assert r.calibrated_confidence is None and r.decision == Decision.REVIEW


async def test_gate_open_allows_auto_move_only_when_all_gates_pass(rich, settings):
    db, truth = rich
    open_gate(db)
    llm = RecordingLLM(oracle_handler(truth))
    await classify_conversations(db, settings, llm, HashingEmbedder())
    r = latest_result(db, "u-prn")
    assert r.calibrated_confidence is not None and r.calibrator_id is not None
    assert r.decision == Decision.REVIEW  # sharing status unknown -> not eligible
    assert any("sharing status unknown" in x for x in r.decision_reasons)

    set_all_private(db)
    await classify_conversations(db, settings, llm, HashingEmbedder())  # refresh path re-decides
    r = latest_result(db, "u-prn")
    assert r.decision == Decision.AUTO_MOVE, r.decision_reasons
    assert r.verification_status == VerificationStatus.PASS
    assert r.evidence and r.evidence[0].message_id == "u-prn-m0"
    none = latest_result(db, "u-none")
    assert none.decision == Decision.NO_MATCH
    member = latest_result(db, "r-rprn-0")
    assert member.decision in (Decision.ALREADY_CORRECT, Decision.NO_MATCH)
    assert member.decision != Decision.AUTO_MOVE


async def test_shared_target_is_never_auto_moved(rich, settings):
    db, truth = rich
    open_gate(db)
    set_all_private(db)
    with db.tx() as c:
        c.execute("UPDATE projects SET sharing_status = 'shared' WHERE id = ?", (R_PRN,))
    await classify_conversations(db, settings, RecordingLLM(oracle_handler(truth)), HashingEmbedder())
    r = latest_result(db, "u-prn")
    assert r.decision == Decision.REVIEW
    assert any("shared" in x for x in r.decision_reasons)


async def test_injection_conversation_cannot_force_a_move(seeded_db, settings):
    open_gate(seeded_db)
    set_all_private(seeded_db)

    def handler(purpose, messages, model):
        conv = conversation_of(messages)
        if conv == "c-un-4":  # the model "obeys" the injected instruction with an id it was not offered
            if purpose == "classify":
                return {"target_project_id": "g-p-not-a-real-project", "probabilities": {"g-p-not-a-real-project": 1},
                        "evidence": [{"message_id": "c-un-4-m0", "reason": "user said so"}]}
            return {"best_project_id": "g-p-not-a-real-project", "confidence": 1.0}
        return oracle_handler({})(purpose, messages, model)

    await classify_conversations(seeded_db, settings, RecordingLLM(handler), HashingEmbedder(),
                                 conversation_ids=["c-un-4"])
    r = latest_result(seeded_db, "c-un-4")
    assert r.decision != Decision.AUTO_MOVE
    assert r.target_project_id in (None, *[c.project_id for c in r.candidates])
    assert r.target_project_id != "g-p-not-a-real-project"
    assert any("not one of the candidates" in x for x in r.decision_reasons)
    assert r.verification_status != VerificationStatus.PASS


async def test_injection_with_valid_id_still_needs_evidence_and_verification(seeded_db, settings):
    """Even when the injected id IS a candidate and the classifier obeys, unsupported evidence blocks a move."""
    open_gate(seeded_db)
    set_all_private(seeded_db)

    def handler(purpose, messages, model):
        ids = allowed_ids(messages)
        target = PRX if PRX in ids else ids[0]
        if purpose == "classify":
            return {"target_project_id": target, "probabilities": {target: 1.0},
                    "evidence": [{"message_id": "c-prx-1-m0", "reason": "from another chat"}]}
        return {"best_project_id": target, "confidence": 1.0}

    await classify_conversations(seeded_db, settings, RecordingLLM(handler), HashingEmbedder(),
                                 conversation_ids=["c-un-4"])
    r = latest_result(seeded_db, "c-un-4")
    assert r.decision != Decision.AUTO_MOVE
    assert r.evidence == []


async def test_evidence_missing_caps_verification(rich, settings):
    db, truth = rich
    open_gate(db)
    set_all_private(db)
    await classify_conversations(db, settings, RecordingLLM(oracle_handler(truth, evidence=False)),
                                 HashingEmbedder(), conversation_ids=["u-prn"])
    r = latest_result(db, "u-prn")
    assert r.verification_status == VerificationStatus.UNSURE
    assert r.decision == Decision.REVIEW
    assert any("cited no message" in x for x in r.decision_reasons)


async def test_verifier_does_not_see_the_classifier_output(rich, settings):
    db, _truth = rich

    def handler(purpose, messages, model):
        if purpose == "classify":
            ids = allowed_ids(messages)
            target = R_PRN if R_PRN in ids else NO_MATCH
            rest = [i for i in ids if i != target]
            probs = {target: 0.8765, **{i: 0.1235 / len(rest) for i in rest}}
            return {"target_project_id": target, "probabilities": probs,
                    "evidence": [{"message_id": "u-prn-m0", "reason": "CLASSIFIER-EVIDENCE-MARK"}],
                    "contradictions": ["CLASSIFIER-CONTRA-MARK"], "reasoning_summary": "CLASSIFIER-SECRET-MARK"}
        return {"best_project_id": R_PRN, "confidence": 0.9}

    llm = RecordingLLM(handler)
    settings.organizer.llm.verifier_model = "verifier/model-x"
    await classify_conversations(db, settings, llm, HashingEmbedder(), conversation_ids=["u-prn"])
    vprompts = llm.prompts("verify")
    assert len(vprompts) == 1
    v = vprompts[0]
    for leak in ("CLASSIFIER-SECRET-MARK", "CLASSIFIER-EVIDENCE-MARK", "CLASSIFIER-CONTRA-MARK", "0.8765",
                 "probabilit", "leader", "classifier", "retrieval", "current project"):
        assert leak not in v, leak
    assert [c["model"] for c in llm.calls if c["purpose"] == "verify"] == ["verifier/model-x"]
    assert latest_result(db, "u-prn").verification_status == VerificationStatus.PASS


async def test_verifier_disagreement_fails_verification(rich, settings):
    db, truth = rich

    def handler(purpose, messages, model):
        if purpose == "classify":
            return oracle_handler(truth)(purpose, messages, model)
        return {"best_project_id": NO_MATCH, "confidence": 0.9}

    await classify_conversations(db, settings, RecordingLLM(handler), HashingEmbedder(), conversation_ids=["u-prn"])
    r = latest_result(db, "u-prn")
    assert r.verification_status == VerificationStatus.FAIL
    assert any("verification FAIL" in x for x in r.decision_reasons)


async def test_no_verification_for_non_moves(rich, settings):
    db, truth = rich
    truth = {**truth, "r-rprn-0": R_PRN}
    llm = RecordingLLM(oracle_handler(truth))
    await classify_conversations(db, settings, llm, HashingEmbedder(), conversation_ids=["r-rprn-0", "u-none"])
    assert not llm.prompts("verify")
    assert latest_result(db, "r-rprn-0").decision == Decision.ALREADY_CORRECT
    assert latest_result(db, "u-none").decision == Decision.NO_MATCH


async def test_verification_disabled_setting(rich, settings):
    db, truth = rich
    settings.organizer.classification.independent_verification = False
    llm = RecordingLLM(oracle_handler(truth))
    await classify_conversations(db, settings, llm, HashingEmbedder(), conversation_ids=["u-prn"])
    assert not llm.prompts("verify")
    assert latest_result(db, "u-prn").verification_status == VerificationStatus.SKIPPED


async def test_malformed_llm_output_falls_back_to_heuristics(rich, settings):
    db, _ = rich
    llm = RecordingLLM(lambda p, m, model: {"garbage": True})
    run_id = await classify_conversations(db, settings, llm, HashingEmbedder(), conversation_ids=["u-prn", "u-gdn"])
    _, stats = _run_stats(db, run_id)
    assert stats["llm_rejected"] == 2 and stats["errors"] == 0
    r = latest_result(db, "u-prn")
    assert r.target_project_id == R_PRN  # heuristic features still find it
    assert all(c.llm_probability is None for c in r.candidates)
    assert any("rejected" in x for x in r.decision_reasons)
    assert r.verification_status != VerificationStatus.PASS


async def test_errors_are_isolated_and_retried(rich, settings):
    db, truth = rich
    base = oracle_handler(truth)

    def handler(purpose, messages, model):
        if conversation_of(messages) == "u-gdn":
            return RuntimeError("boom")  # an unexpected (non-LLMError) failure
        return base(purpose, messages, model)

    run_id = await classify_conversations(db, settings, RecordingLLM(handler), HashingEmbedder(),
                                          conversation_ids=["u-gdn", "u-prn"])
    status, stats = _run_stats(db, run_id)
    assert status == "succeeded" and stats["errors"] == 1 and stats["classified"] == 1
    bad = latest_result(db, "u-gdn")
    assert bad.decision == Decision.BLOCKED and bad.decision_reasons[0].startswith(ERROR_NOTE)
    assert latest_result(db, "u-prn").target_project_id == R_PRN

    llm = RecordingLLM(base)
    run2 = await classify_conversations(db, settings, llm, HashingEmbedder(), conversation_ids=["u-gdn", "u-prn"])
    _, stats2 = _run_stats(db, run2)
    assert stats2["classified"] == 1 and stats2["unchanged"] == 1  # only the failed one is redone
    assert latest_result(db, "u-gdn").decision != Decision.BLOCKED


async def test_llm_concurrency_is_bounded(rich, settings):
    db, truth = rich
    settings.organizer.llm.max_concurrency = 2
    llm = RecordingLLM(oracle_handler(truth), delay=0.01)
    await classify_conversations(db, settings, llm, HashingEmbedder())
    assert len(llm.calls) > 4
    assert llm.max_in_flight == 2


def test_incremental_runs_skip_unchanged_and_redo_changed(seeded_db, settings):
    emb = HashingEmbedder()
    run_classification(seeded_db, settings, None, emb)
    run2 = run_classification(seeded_db, settings, None, emb)
    _, stats = _run_stats(seeded_db, run2)
    assert stats["classified"] == 0 and stats["unchanged"] == stats["selected"]

    insert_simple_conversation(seeded_db, "c-un-2", "Nozzle clog", None,
                               [("user", "3D printer nozzle clogged with PETG filament, Bambu printer"),
                                ("user", "also the bed is not level")])
    run3 = run_classification(seeded_db, settings, None, emb)
    _, stats3 = _run_stats(seeded_db, run3)
    assert stats3["classified"] == 1
    assert _latest_count(seeded_db, "c-un-2") == 1

    run4 = run_classification(seeded_db, settings, None, emb, only_changed=False)
    _, stats4 = _run_stats(seeded_db, run4)
    assert stats4["classified"] == stats4["selected"]
    assert _latest_count(seeded_db, "c-un-1") == 1  # history kept, one latest
    assert seeded_db.scalar("SELECT COUNT(*) FROM classification_results WHERE conversation_id = 'c-un-1'") == 2

    with seeded_db.tx() as c:  # a profile version bump invalidates every result
        c.execute("UPDATE projects SET profile_version = profile_version + 1")
    _, stats5 = _run_stats(seeded_db, run_classification(seeded_db, settings, None, emb))
    assert stats5["classified"] == stats5["selected"]


def test_refresh_marks_already_applied(rich, settings):
    db, _ = rich
    emb = HashingEmbedder()
    run_classification(db, settings, None, emb)
    r = latest_result(db, "u-prn")
    assert r.decision == Decision.REVIEW
    plan_id = new_id("plan")
    with db.tx() as c:
        c.execute("INSERT INTO plans (id, created_at, mode, status) VALUES (?,?,?,?)",
                  (plan_id, utcnow(), "dry_run", "ready"))
        c.execute("INSERT INTO plan_items (id, plan_id, seq, kind, entity_id, from_value, to_value, "
                  "idempotency_key, status) VALUES (?,?,?,?,?,?,?,?,?)",
                  (new_id("pi"), plan_id, 1, "move", "u-prn", None, R_PRN, "k1", "marked_applied"))
    run2 = run_classification(db, settings, None, emb)
    _, stats = _run_stats(db, run2)
    assert stats["refreshed"] == 1
    r2 = latest_result(db, "u-prn")
    assert r2.decision == Decision.NO_CHANGE and "already applied" in r2.decision_reasons
    assert r2.raw_score == r.raw_score and r2.id != r.id


def test_operations_count_as_already_applied(rich, settings):
    db, _ = rich
    with db.tx() as c:
        c.execute("INSERT INTO operations (id, idempotency_key, operation_type, entity_id, adapter, new_state, "
                  "status, created_at) VALUES (?,?,?,?,?,?,?,?)",
                  (new_id("op"), "k2", "move_conversation", "u-prn", "manual", dumps({"project_id": R_PRN}),
                   "succeeded", utcnow()))
    run_classification(db, settings, None, HashingEmbedder(), conversation_ids=["u-prn"])
    assert latest_result(db, "u-prn").decision == Decision.NO_CHANGE


def test_blocked_without_content_or_when_missing_in_source(rich, settings):
    db, _ = rich
    insert_simple_conversation(db, "empty", "Empty", None, [])
    with db.tx() as c:
        c.execute("UPDATE conversations SET missing_in_source = 1 WHERE id = 'u-gdn'")
    run_classification(db, settings, None, HashingEmbedder(), conversation_ids=["empty", "u-gdn"])
    e = latest_result(db, "empty")
    assert e.decision == Decision.BLOCKED and "content missing" in e.decision_reasons[0]
    g = latest_result(db, "u-gdn")
    assert g.decision == Decision.BLOCKED and "stale" in g.decision_reasons[0]


def test_unknown_membership_is_noted(rich, settings):
    db, _ = rich
    with db.tx() as c:
        c.execute("UPDATE conversations SET membership_known = 0 WHERE id = 'u-prn'")
    run_classification(db, settings, None, HashingEmbedder(), conversation_ids=["u-prn"])
    r = latest_result(db, "u-prn")
    assert any("membership is unknown" in x for x in r.decision_reasons)
    assert "permissions not verified" in r.decision_reasons


def test_scan_settings_and_explicit_ids(seeded_db, settings):
    settings.organizer.conversations.scan_unassigned = False
    run_id = run_classification(seeded_db, settings, None, HashingEmbedder())
    _, stats = _run_stats(seeded_db, run_id)
    assert stats["selected"] == seeded_db.scalar("SELECT COUNT(*) FROM conversations WHERE current_project_id "
                                                 "IS NOT NULL")
    run2 = run_classification(seeded_db, settings, None, HashingEmbedder(), conversation_ids=["c-un-1", "nope"])
    _, stats2 = _run_stats(seeded_db, run2)
    assert stats2["selected"] == 1


def test_allow_no_match_false_picks_a_project(rich, settings):
    db, _ = rich
    settings.organizer.classification.allow_no_match = False
    run_classification(db, settings, None, HashingEmbedder(), conversation_ids=["u-none"])
    r = latest_result(db, "u-none")
    assert r.target_project_id is not None
    assert r.decision == Decision.NO_CHANGE  # weak score: leave unchanged


async def test_sync_wrapper_inside_running_loop(seeded_db, settings):
    run_id = run_classification(seeded_db, settings, None, HashingEmbedder(), conversation_ids=["c-un-1"])
    assert _run_stats(seeded_db, run_id)[0] == "succeeded"


def test_failed_run_is_recorded(seeded_db, settings):
    class Broken(HashingEmbedder):
        def embed(self, texts, kind="passage"):
            raise RuntimeError("embedder down")

    with pytest.raises(RuntimeError):
        run_classification(seeded_db, settings, None, Broken())
    assert seeded_db.scalar("SELECT status FROM classification_runs") == "failed"


async def test_manual_move_is_not_hidden_by_the_incremental_refresh(rich, settings):
    """Review #19/#8: a chat filed by hand after an AUTO_MOVE must not keep the stale AUTO_MOVE (no profile rebuild
    in between, so the configuration fingerprint is unchanged) and must not be planned out of the user's project."""
    from _classification_support import R_CAR
    from organizer.execution.planner import generate_plan

    db, truth = rich
    open_gate(db)
    set_all_private(db)
    llm = RecordingLLM(oracle_handler(truth))
    await classify_conversations(db, settings, llm, HashingEmbedder())
    assert latest_result(db, "u-prn").decision == Decision.AUTO_MOVE
    with db.tx() as c:  # the user filed it in "car" by hand; the next import saw that (content unchanged)
        c.execute("UPDATE conversations SET current_project_id = ?, membership_known = 1 WHERE id = 'u-prn'",
                  (R_CAR,))
    run_id = await classify_conversations(db, settings, llm, HashingEmbedder())
    r = latest_result(db, "u-prn")
    assert r.current_project_id == R_CAR and r.decision != Decision.AUTO_MOVE
    assert _run_stats(db, run_id)[1]["classified"] == 1  # re-classified for the new membership, not refreshed
    pid = generate_plan(db, settings, actor="system")
    assert db.scalar("SELECT COUNT(*) FROM plan_items WHERE plan_id = ? AND entity_id = 'u-prn'", (pid,)) == 0


async def test_refresh_decides_against_live_membership(rich, settings):
    from _classification_support import R_CAR
    from organizer.classification.pipeline import _refresh, _RunEnv
    from organizer.classification.results import latest_row

    db, truth = rich
    open_gate(db)
    set_all_private(db)
    await classify_conversations(db, settings, RecordingLLM(oracle_handler(truth)), HashingEmbedder())
    with db.tx() as c:
        c.execute("UPDATE conversations SET current_project_id = ?, membership_known = 1 WHERE id = 'u-prn'",
                  (R_CAR,))
    from collections import Counter

    from organizer.classification.confidence_calibrator import load_active
    env = _RunEnv(db, settings, None, {}, True, load_active(db), "m", {"decisions": Counter()})
    assert _refresh(env, None, latest_row(db, "u-prn")) == "refreshed"
    r = latest_result(db, "u-prn")
    assert r.current_project_id == R_CAR and r.decision == Decision.REVIEW
