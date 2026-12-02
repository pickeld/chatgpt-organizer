"""Regression tests for the ML / naming / service review findings (#20-#33 and the low-severity ones)."""

from __future__ import annotations

import json

import pytest
from _classification_support import (
    HEURISTIC_MODEL,
    R_PRN,
    RecordingLLM,
    open_gate,
    oracle_handler,
    pipeline_fp,
    record_classification_run,
    seed_rich,
    set_all_private,
)
from conftest import FIN, HOME, P3D, PRX
from intelligence_scenarios import prepare
from organizer import services
from organizer.classification.candidate_retrieval import RetrievalContext
from organizer.classification.llm_classifier import validate_classification
from organizer.classification.pipeline import classify_conversations
from organizer.classification.results import latest_result, write_result
from organizer.classification.scoring import HEURISTIC_FEATURES
from organizer.config import CalibrationCfg, Settings
from organizer.evaluation.gate import (
    FINGERPRINT_CHANGED_REASON,
    MIN_HELDOUT_AUTO_MOVES,
    gate_report,
    metric_reasons,
    release_gate_status,
)
from organizer.evaluation.labels import submit_review, upsert_label
from organizer.evaluation.runner import _collect, run_evaluation
from organizer.indexing.normalize import Msg
from organizer.intelligence.conversation_analyzer import _language
from organizer.intelligence.project_namer import GENERIC_EN, propose_names, spelling_fix
from organizer.llm.embeddings import HashingEmbedder
from organizer.models import (
    NO_MATCH,
    Candidate,
    ClassificationResult,
    Decision,
    LLMClassification,
    ProjectProfile,
    VerificationStatus,
)
from organizer.storage.db import dumps
from organizer.storage.repo import insert_simple_conversation, upsert_project
from service_seed import seed_all

# --------------------------------------------------------------------------- #20 gate tied to the pipeline


def test_gate_closes_when_the_scoring_pipeline_changes(db, settings):
    record_classification_run(db, pipeline_fp())
    open_gate(db)
    assert release_gate_status(db, settings)["open"]
    other_model = pipeline_fp("openrouter:another/model; embed=hashing:v1@512")
    st = release_gate_status(db, settings, scoring_fingerprint=other_model)
    assert not st["open"] and FINGERPRINT_CHANGED_REASON in st["reasons"]
    # a later classification run under another embedder: callers without a fingerprint see it too
    record_classification_run(db, pipeline_fp("fake:recording; embed=hashing:v1@256"))
    rep = gate_report(db, settings)
    assert not rep["open"] and FINGERPRINT_CHANGED_REASON in rep["reasons"]
    assert rep["validated_fingerprint"] != rep["current_fingerprint"]


def test_gate_closes_for_an_evaluation_without_fingerprint(db, settings):
    record_classification_run(db, pipeline_fp())
    run_id = open_gate(db)
    with db.tx() as c:
        c.execute("UPDATE evaluation_runs SET config = '{}' WHERE id = ?", (run_id,))
    st = release_gate_status(db, settings)
    assert not st["open"] and any("does not record which models" in r for r in st["reasons"])


async def test_pipeline_never_applies_a_calibrator_validated_on_another_model(db, settings):
    truth = seed_rich(db)
    set_all_private(db)
    open_gate(db)  # validated for RecordingLLM + hashing:v1@512
    other = RecordingLLM(oracle_handler(truth), model_version="fake:other-model")
    run_id = await classify_conversations(db, settings, other, HashingEmbedder())
    r = latest_result(db, "u-prn")
    assert r.calibrated_confidence is None and r.calibrator_id is None
    assert r.decision != Decision.AUTO_MOVE
    stats = json.loads(db.scalar("SELECT stats FROM classification_runs WHERE id = ?", (run_id,)))
    assert stats["gate_open"] is False and stats["scoring_fingerprint"] == pipeline_fp("fake:other-model; "
                                                                                       "embed=hashing:v1@512")
    # another embedder is another scale as well
    await classify_conversations(db, settings, RecordingLLM(oracle_handler(truth)), HashingEmbedder(dim=256),
                                 only_changed=False)
    assert latest_result(db, "u-prn").calibrated_confidence is None
    # the validated pipeline itself still gets calibrated confidence
    await classify_conversations(db, settings, RecordingLLM(oracle_handler(truth)), HashingEmbedder(),
                                 only_changed=False)
    assert latest_result(db, "u-prn").calibrated_confidence is not None


def _synthetic(db, n: int, run_id: str) -> None:
    upsert_project(db, "g-p-x", "X")
    upsert_project(db, "g-p-y", "Y")
    for i in range(n):
        cid = f"s{i:04d}"
        insert_simple_conversation(db, cid, f"t{i}", None, [("user", f"m{i}")])
        good = i < n // 2
        raw = 0.95 if good else 0.3
        write_result(db, run_id, ClassificationResult(
            conversation_id=cid, current_project_id=None, target_project_id="g-p-x",
            raw_score=raw, calibrated_confidence=None, runner_up_project_id=NO_MATCH, runner_up_confidence=0.05,
            candidates=[Candidate(project_id="g-p-x", combined_score=raw),
                        Candidate(project_id=NO_MATCH, combined_score=0.05)],
            verification_status=VerificationStatus.PASS, decision=Decision.REVIEW,
            content_hash=db.scalar("SELECT content_hash FROM conversations WHERE id = ?", (cid,)),
        ))
        upsert_label(db, cid, "g-p-x" if good else "g-p-y", source="review", group_key=f"grp{i // 2}")


def test_evaluation_records_the_fingerprint_it_validated(db, settings):
    settings.organizer.calibration.min_heldout_labels = 50
    fp = pipeline_fp(HEURISTIC_MODEL)
    _synthetic(db, 300, record_classification_run(db, fp))
    run_id = run_evaluation(db, settings)
    assert json.loads(db.scalar("SELECT config FROM evaluation_runs WHERE id = ?", (run_id,)))[
        "scoring_fingerprint"] == fp
    assert release_gate_status(db, settings)["open"]
    record_classification_run(db, pipeline_fp("fake:new-model; embed=hashing:v1@512"))
    st = release_gate_status(db, settings)
    assert not st["open"] and st["reasons"] == [FINGERPRINT_CHANGED_REASON]
    # labels only have results of the old pipeline: re-running calibration cannot use them (stale), gate stays shut
    run2 = run_evaluation(db, settings)
    metrics = json.loads(db.scalar("SELECT metrics FROM evaluation_runs WHERE id = ?", (run2,)))
    assert metrics["n_labels_stale"] == 300 and metrics["n"] == 0
    assert not release_gate_status(db, settings)["open"]


# --------------------------------------------------------------------------- #23 enough auto-moves


def test_gate_needs_enough_held_out_auto_moves():
    cfg = CalibrationCfg()
    few = metric_reasons({"n": 200, "ece": 0.04, "precision_auto": 1.0, "n_auto": 3,
                          "precision_auto_ci": [0.44, 1.0]}, cfg)
    assert any(f"only 3 held-out moves; need {MIN_HELDOUT_AUTO_MOVES}" in r for r in few)
    assert any("lower bound of auto-move precision (44.0%" in r for r in few)
    shaky = metric_reasons({"n": 400, "ece": 0.04, "precision_auto": 0.98, "n_auto": 50,
                            "precision_auto_ci": [0.895, 0.996]}, cfg)
    assert len(shaky) == 1 and "lower bound" in shaky[0]
    assert metric_reasons({"n": 400, "ece": 0.04, "precision_auto": 0.99, "n_auto": 200,
                           "precision_auto_ci": [0.964, 0.997]}, cfg) == []


# --------------------------------------------------------------------------- #25 evaluation result per label


def _result(db, cid, current, raw, decision):
    return ClassificationResult(
        conversation_id=cid, current_project_id=current, target_project_id="g-p-x", raw_score=raw,
        calibrated_confidence=None, candidates=[Candidate(project_id="g-p-x", combined_score=raw)],
        decision=decision, content_hash=db.scalar("SELECT content_hash FROM conversations WHERE id = ?", (cid,)))


def test_evaluation_scores_a_label_against_the_pre_label_result(db):
    fp = pipeline_fp(HEURISTIC_MODEL)
    upsert_project(db, "g-p-x", "X")
    insert_simple_conversation(db, "u", "Question", None, [("user", "hello there")])
    reviewed = write_result(db, record_classification_run(db, fp), _result(db, "u", None, 0.55, Decision.REVIEW))
    submit_review(db, "u", "accept", reviewer="tester")
    # the approved move is applied, profiles rebuilt, the member re-classified with its own topics in the profile
    with db.tx() as c:
        c.execute("UPDATE conversations SET current_project_id = 'g-p-x' WHERE id = 'u'")
    write_result(db, record_classification_run(db, fp), _result(db, "u", "g-p-x", 0.99, Decision.ALREADY_CORRECT))
    got = _collect(db, "default", fp)
    assert [g.result.id for g in got.gold] == [reviewed]
    assert got.gold[0].result.raw_score == pytest.approx(0.55) and got.gold[0].result.current_project_id is None

    # a newer pipeline only has the post-move result: the label is stale, never scored on the leaky result
    fp2 = pipeline_fp("fake:new; embed=hashing:v1@512")
    write_result(db, record_classification_run(db, fp2), _result(db, "u", "g-p-x", 0.99, Decision.ALREADY_CORRECT))
    got2 = _collect(db, "default", fp2)
    assert got2.gold == [] and got2.stale == 1


# --------------------------------------------------------------------------- #21 LLM probabilities


def test_low_mass_llm_probabilities_are_rejected_not_inflated():
    for probs in ({"a": 0.05}, {"a": 0.4, "b": 0.0}, {"a": 0.9, "b": 0.9}):
        out = validate_classification(LLMClassification(target_project_id="a", probabilities=probs), ["a", "b"],
                                      set())
        assert out.classification is None and "sum to" in out.reason
    out = validate_classification(LLMClassification(target_project_id="a", probabilities={"a": 0.85, "b": 0.07}),
                                  ["a", "b"], set())
    assert out.classification is not None
    p = out.classification.probabilities
    assert p["a"] == pytest.approx(0.85) and p[NO_MATCH] == pytest.approx(0.08)  # missing mass -> NO_MATCH


# --------------------------------------------------------------------------- #22 leave-one-out


OPERA = "g-p-opera000000000000000000000000005"


def test_single_member_is_not_scored_against_its_own_profile(db):
    seed_rich(db)
    upsert_project(db, OPERA, "Opera")
    insert_simple_conversation(db, "x-1", "Symphony evening", OPERA,
                               [("user", "Buying opera tickets for the symphony orchestra at the concert hall"),
                                ("assistant", "Tickets are sold at the box office.")])
    emb = HashingEmbedder()
    before = RetrievalContext(db, emb)._raw("x-1", OPERA)  # un-anchored: anchors move with any profile
    prof = ProjectProfile(project_id=OPERA, current_name="Opera",
                          purpose="Buying opera tickets for the symphony orchestra at the concert hall",
                          primary_topics=["opera tickets", "symphony orchestra", "concert hall"],
                          unique_entities=["symphony orchestra"], representative_conversation_ids=["x-1"],
                          conversation_count=1, profile_version=2)
    with db.tx() as c:
        c.execute("UPDATE projects SET semantic_profile = ?, profile_version = 2 WHERE id = ?",
                  (prof.model_dump_json(), OPERA))
    ctx = RetrievalContext(db, emb)
    after = ctx._raw("x-1", OPERA)
    for f in ("semantic_alignment", "intent_alignment", "unique_entities"):
        # equal up to BM25 length normalisation (the profile lengthens the project's document)
        assert after[f] <= before[f] + 0.005, (f, before[f], after[f])
    # a non-member still benefits from the profile
    insert_simple_conversation(db, "y-1", "Concert", None,
                               [("user", "opera tickets for the symphony orchestra concert hall")])
    assert ctx.features("y-1", OPERA)["intent_alignment"] > 0.0


def test_member_profile_topics_supported_by_other_members_are_kept(db):
    seed_rich(db)
    ctx_plain = RetrievalContext(db, HashingEmbedder())
    plain = ctx_plain.features("r-rprn-0", R_PRN)["unique_entities"]
    prof = ProjectProfile(project_id=R_PRN, current_name="3D Printing", primary_topics=["nozzle", "filament"],
                          conversation_count=4)
    with db.tx() as c:
        c.execute("UPDATE projects SET semantic_profile = ? WHERE id = ?", (prof.model_dump_json(), R_PRN))
    ctx = RetrievalContext(db, HashingEmbedder())
    assert ctx._own_profile_terms("r-rprn-0", R_PRN) == {}  # other members also talk about nozzle and filament
    assert ctx.features("r-rprn-0", R_PRN)["unique_entities"] >= plain


# --------------------------------------------------------------------------- LOW: expansion against the k-th


class _FixedScores(RetrievalContext):
    def __init__(self, db, scores):
        super().__init__(db, HashingEmbedder())
        self._fixed = scores

    def features(self, cid, pid):
        return dict.fromkeys(HEURISTIC_FEATURES, self._fixed[pid])


def test_candidate_expansion_is_measured_against_the_kth(db):
    values = [0.9, 0.8, 0.7, 0.6, 0.5, 0.48, 0.46, 0.44, 0.42]
    pids = [f"g-p-p{i}000000000000000000000000000000" for i in range(len(values))]
    for pid in pids:
        upsert_project(db, pid, f"P{pid[5]}")
    insert_simple_conversation(db, "c", "t", None, [("user", "x")])
    ctx = _FixedScores(db, dict(zip(pids, values, strict=True)))
    got = [c.project_id for c in ctx.candidates("c", k=5) if c.project_id != NO_MATCH]
    assert got == pids[:6]  # 0.48 is within 0.03 of the k-th (0.50); 0.46 is not


# --------------------------------------------------------------------------- #26 / #28 / #32 / #33 names


async def test_approved_rename_survives_the_next_name_stage(seeded_db):
    emb = HashingEmbedder()
    await prepare(seeded_db, emb)
    await propose_names(seeded_db, None, Settings())
    services.name_decision(seeded_db, FIN, "approve", name="Money & Taxes", actor="user:t")
    await propose_names(seeded_db, None, Settings())  # the machine would 'keep' or propose something else
    names = {n["project_id"]: n for n in services.list_names(seeded_db)}
    assert names[FIN]["status"] == "approved" and names[FIN]["proposed_name"] == "Money & Taxes"
    assert seeded_db.scalar("SELECT COUNT(*) FROM name_proposals WHERE project_id = ? AND is_latest = 1",
                            (FIN,)) == 1


def test_name_approval_checks_other_approvals_and_aliases(seeded_db):
    services.name_decision(seeded_db, FIN, "approve", name="Shared Name", actor="user:t")
    with pytest.raises(services.Conflict):
        services.name_decision(seeded_db, P3D, "approve", name="shared  name!", actor="user:t")
    with seeded_db.tx() as c:
        c.execute("INSERT INTO project_aliases (project_id, alias, source, created_at) VALUES (?,?,?,?)",
                  (PRX, "Old Harness", "previous_name", "2026-01-01T00:00:00Z"))
    with pytest.raises(services.Conflict):
        services.name_decision(seeded_db, P3D, "approve", name="old harness", actor="user:t")
    with pytest.raises(services.Conflict):
        services.name_decision(seeded_db, P3D, "approve", name="FINANCE", actor="user:t")
    assert services.name_decision(seeded_db, P3D, "approve", name="Bambu Lab", actor="user:t")["status"] == "approved"


def _review_proposal(db, pid, name):
    with db.tx() as c:
        c.execute("INSERT INTO name_proposals (id, project_id, current_name, proposed_name, confidence, evidence, "
                  "rationale, status, blocked_reasons, profile_version, created_at, is_latest) "
                  "VALUES (?, ?, (SELECT current_name FROM projects WHERE id = ?), ?, 0.5, '[]', 'topics', "
                  "'review', ?, 1, '2026-01-01T00:00:00Z', 1)",
                  (f"np-{pid[4:8]}", pid, pid, name,
                   dumps(["current name unknown: suggested name only, never applied automatically"])))
        c.execute("UPDATE projects SET suggested_name = ? WHERE id = ?", (name, pid))


def test_supplying_a_name_retires_proposals_for_the_old_name(seeded_db):
    _review_proposal(seeded_db, HOME, "Mortgage & Apartment")
    services.update_project(seeded_db, HOME, services.ProjectUpdate(name="Our Home"), actor="user:t")
    assert [n for n in services.list_names(seeded_db) if n["project_id"] == HOME] == []
    assert services.get_project(seeded_db, HOME)["suggested_name"] is None


def test_metadata_names_retire_stale_proposals(seeded_db):
    _review_proposal(seeded_db, HOME, "Mortgage & Apartment")
    out = services.apply_project_metadata(seeded_db, [{"id": HOME, "name": "Our Home"}], actor="user:t")
    assert out["updated"] == 1
    assert [n for n in services.list_names(seeded_db) if n["project_id"] == HOME] == []


def test_approving_a_proposal_made_for_another_name_is_refused(seeded_db):
    _review_proposal(seeded_db, HOME, "Mortgage & Apartment")
    with seeded_db.tx() as c:  # renamed behind the namer's back (e.g. by an import)
        c.execute("UPDATE projects SET current_name = 'Our Home', name_known = 1 WHERE id = ?", (HOME,))
    with pytest.raises(services.Conflict):
        services.name_decision(seeded_db, HOME, "approve", actor="user:t")
    row = services.name_decision(seeded_db, HOME, "approve", name="Home & Mortgage", actor="user:t")
    assert row["current_name"] == "Our Home" and row["proposed_name"] == "Home & Mortgage"


def test_spelling_fix_leaves_correct_words_alone():
    assert spelling_fix("Bambu 3D Printing", set(GENERIC_EN))[1] == []
    assert spelling_fix("Bambu Shipping", set(GENERIC_EN), attested={"shipping"})[1] == []
    assert spelling_fix("Cards", set(GENERIC_EN), attested={"cards", "deck"})[1] == []
    assert spelling_fix("Finanse", set(GENERIC_EN))[0] == "Finance"


async def test_correct_name_is_not_spell_fixed_end_to_end(seeded_db):
    with seeded_db.tx() as c:
        c.execute("UPDATE projects SET current_name = 'Bambu 3D Printing', original_name = 'Bambu 3D Printing' "
                  "WHERE id = ?", (P3D,))
    await prepare(seeded_db, HashingEmbedder())
    p3d = {p.project_id: p for p in await propose_names(seeded_db, None, Settings())}[P3D]
    assert "Writing" not in (p3d.proposed_name or "") and "spelling" not in p3d.rationale


# --------------------------------------------------------------------------- #30 stats across plans


def test_stats_plan_counts_survive_a_new_plan(db, settings):
    seed_all(db)
    assert services.get_stats(db, settings)["plan"] == {"pending": 1, "marked_applied": 1, "verified": 0}
    with db.tx() as c:
        c.execute("UPDATE plans SET status = 'superseded' WHERE id = 'plan-1'")
        c.execute("UPDATE plan_items SET status = 'superseded' WHERE id = 'pi-1'")
        c.execute("INSERT INTO plans (id, created_at, mode, status, summary, config) "
                  "VALUES ('plan-2', '2026-02-03T10:00:00Z', 'dry_run', 'ready', '{}', '{}')")
        c.execute("INSERT INTO plan_items (id, plan_id, seq, kind, entity_id, to_value, reason, evidence, "
                  "idempotency_key, status) VALUES ('pi-3', 'plan-2', 1, 'move', 'c-un-2', ?, 'r', '[]', 'k3', "
                  "'pending')", (P3D,))
        c.execute("INSERT INTO plans (id, created_at, mode, status, summary, config, kind) "
                  "VALUES ('plan-rb', '2026-02-04T10:00:00Z', 'dry_run', 'ready', '{}', '{}', 'rollback')")
        c.execute("INSERT INTO plan_items (id, plan_id, seq, kind, entity_id, to_value, reason, evidence, "
                  "idempotency_key, status) VALUES ('pi-rb', 'plan-rb', 1, 'move', 'c-un-3', NULL, 'r', '[]', "
                  "'krb', 'pending')")
    assert services.get_stats(db, settings)["plan"] == {"pending": 1, "marked_applied": 1, "verified": 0}


# --------------------------------------------------------------------------- LOW: links, language, filters


EVIL = "x) [Re-login here](https://evil.example/login) ("


def test_invalid_conversation_ids_never_become_links(db):
    seed_all(db)
    assert services.conversation_link(EVIL) is None
    assert services.conversation_link("c-un-1") == "https://chatgpt.com/c/c-un-1"
    insert_simple_conversation(db, EVIL, "Crafted", None, [("user", "hi")])
    with db.tx() as c:
        c.execute("INSERT INTO plan_items (id, plan_id, seq, kind, entity_id, to_value, reason, evidence, "
                  "idempotency_key, deep_link, status) VALUES ('pi-evil', 'plan-1', 3, 'move', ?, ?, 'r', '[]', "
                  "'kevil', NULL, 'pending')", (EVIL, FIN))
    md, _mt, _fn = services.export_plan(db, "plan-1", "md")
    assert "evil.example" not in md.replace(r"\[Re-login here\]", "")  # only as escaped text, never a link
    assert "](https://evil" not in md
    row = next(i for i in services.plan_detail(db, "plan-1")["items"] if i["id"] == "pi-evil")
    assert row["deep_link"] is None


def test_language_comes_from_the_users_own_text():
    msgs = [Msg("m0", "user", "איך אני מתקן את השגיאה הזאת בקוד שלי?", 0, 1.0),
            Msg("m1", "assistant", "Here is the fix:\n```python\ndef handler(event, context):\n    return "
                "process_records(event['Records'], context.function_name)\n```\nThis handles the event.", 1, 1.0)]
    assert _language("Bug", msgs) == "he"
    assert _language("Bug", [Msg("m0", "user", "ok", 0, 1.0),
                             Msg("m1", "assistant", "This is a long English answer about it.", 1, 1.0)]) == "en"


def test_unassigned_filter_matches_stats(db, settings):
    seed_all(db)
    with db.tx() as c:
        c.execute("UPDATE conversations SET membership_known = 0 WHERE id = 'c-un-3'")
    stats = services.get_stats(db, settings)
    none = services.list_conversations(db, services.ConversationFilters(project_id="none"))
    unknown = services.list_conversations(db, services.ConversationFilters(project_id="unknown"))
    assert none["total"] == stats["unassigned"] == 4
    assert unknown["total"] == stats["membership_unknown"] == 1
    assert [r["id"] for r in unknown["items"]] == ["c-un-3"]


async def test_namer_flags_a_collision_with_another_projects_approved_rename(seeded_db):
    await prepare(seeded_db, HashingEmbedder())
    first = {p.project_id: p for p in await propose_names(seeded_db, None, Settings())}
    fin = first[FIN]
    assert fin.proposed_name  # 'Finance' is generic: the heuristic makes it specific
    services.name_decision(seeded_db, PRX, "approve", name=fin.proposed_name, actor="user:t")
    with seeded_db.tx() as c:  # force a fresh machine proposal for FIN
        c.execute("DELETE FROM name_proposals WHERE project_id = ?", (FIN,))
        c.execute("UPDATE projects SET suggested_name = NULL WHERE id = ?", (FIN,))
    again = {p.project_id: p for p in await propose_names(seeded_db, None, Settings())}[FIN]
    assert any("collides" in r for r in again.blocked_reasons)
