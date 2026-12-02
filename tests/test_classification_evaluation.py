"""Review queue -> labels -> evaluation run -> release gate."""

from __future__ import annotations

import json

import pytest
from _classification_support import (
    HEURISTIC_MODEL,
    R_GDN,
    R_PRN,
    open_gate,
    pipeline_fp,
    record_classification_run,
    seed_rich,
)
from organizer.classification.confidence_calibrator import load_active
from organizer.classification.pipeline import run_classification
from organizer.classification.results import ERROR_NOTE, latest_result, write_result
from organizer.evaluation.gate import NO_RUN_REASON, gate_report, release_gate_status
from organizer.evaluation.labels import (
    import_labels,
    label_stats,
    review_queue,
    submit_review,
    upsert_label,
)
from organizer.evaluation.runner import run_evaluation, select_method
from organizer.llm.embeddings import HashingEmbedder
from organizer.models import (
    NO_MATCH,
    Candidate,
    ClassificationResult,
    Decision,
    VerificationStatus,
)
from organizer.storage.repo import insert_simple_conversation, upsert_project


@pytest.fixture
def reviewed(db, settings):
    truth = seed_rich(db)
    run_classification(db, settings, None, HashingEmbedder())
    return db, truth


# --------------------------------------------------------------------------- review queue & labels


def test_review_queue_lists_open_review_items(reviewed):
    db, _ = reviewed
    q = review_queue(db, limit=50)
    ids = [it["conversation"]["id"] for it in q["items"]]
    assert q["total"] == len(ids) >= 4
    assert {"u-fin", "u-prn", "u-gdn", "u-car"} <= set(ids)
    first = q["items"][0]
    assert first["result"]["decision"] == "REVIEW"
    assert first["preview"] and first["preview"][0]["role"] == "user"
    page = review_queue(db, limit=1, offset=1)
    assert page["total"] == q["total"] and page["items"][0]["conversation"]["id"] == ids[1]


def test_accept_choose_no_match_skip(reviewed, settings):
    db, _ = reviewed
    total = review_queue(db)["total"]

    out = submit_review(db, "u-prn", "accept", reviewer="alice")
    assert out["ok"] and out["label_id"] and out["next_conversation_id"] not in (None, "u-prn")
    lab = db.one("SELECT * FROM labels WHERE id = ?", (out["label_id"],))
    assert lab["project_id"] == R_PRN and lab["source"] == "review" and lab["group_key"] == "u-prn"

    out = submit_review(db, "u-gdn", "choose", project_id=R_GDN, reviewer="alice", note="obvious")
    assert db.scalar("SELECT project_id FROM labels WHERE id = ?", (out["label_id"],)) == R_GDN

    out = submit_review(db, "u-car", "no_match", reviewer="alice")
    assert db.scalar("SELECT project_id FROM labels WHERE id = ?", (out["label_id"],)) is None

    out = submit_review(db, "u-fin", "skip", reviewer="alice")
    assert out["label_id"] is None
    assert db.scalar("SELECT COUNT(*) FROM labels WHERE conversation_id = 'u-fin'") == 0

    assert review_queue(db)["total"] == total - 4
    assert db.scalar("SELECT COUNT(*) FROM review_decisions") == 4
    audit = db.query("SELECT actor, details FROM audit_log WHERE action = 'review_decision'")
    assert len(audit) == 4 and audit[0]["actor"] == "user:alice"
    assert "obvious" not in "".join(a["details"] for a in audit)  # notes stay out of the audit log

    # a fresh classification brings back the skipped item, not the decided ones
    run_classification(db, settings, None, HashingEmbedder(), only_changed=False)
    ids = {it["conversation"]["id"] for it in review_queue(db)["items"]}
    assert "u-fin" in ids and not ids & {"u-prn", "u-gdn", "u-car"}


def test_relabelling_updates_the_same_label(reviewed):
    db, _ = reviewed
    a = submit_review(db, "u-prn", "accept", reviewer="bob")["label_id"]
    b = submit_review(db, "u-prn", "choose", project_id=R_GDN, reviewer="bob")["label_id"]
    assert a == b and db.scalar("SELECT project_id FROM labels WHERE id = ?", (a,)) == R_GDN


def test_review_validation(reviewed):
    db, _ = reviewed
    with pytest.raises(LookupError):
        submit_review(db, "nope", "accept", reviewer="x")
    with pytest.raises(ValueError):
        submit_review(db, "u-prn", "approve", reviewer="x")
    with pytest.raises(ValueError):
        submit_review(db, "u-prn", "choose", project_id="g-p-unknown", reviewer="x")
    with pytest.raises(ValueError):
        submit_review(db, "u-prn", "choose", reviewer="x")
    with pytest.raises(ValueError):
        submit_review(db, "u-prn", "accept", reviewer=" ")
    insert_simple_conversation(db, "fresh", "Fresh", None, [("user", "hello")])
    with pytest.raises(ValueError):
        submit_review(db, "fresh", "accept", reviewer="x")


def test_related_group_key_from_metadata(db):
    seed_rich(db)
    insert_simple_conversation(db, "g1", "Part 1", None, [("user", "x")], metadata={"group": "thread-7"})
    out = submit_review(db, "g1", "no_match", reviewer="x")
    assert db.scalar("SELECT group_key FROM labels WHERE id = ?", (out["label_id"],)) == "thread-7"


def test_import_labels(reviewed, tmp_path):
    db, _ = reviewed
    lines = [
        {"conversation_id": "u-prn", "project_id": R_PRN, "group": "grp-1"},
        {"conversation_id": "u-none", "project_id": None},
        {"conversation_id": "u-car", "project_id": NO_MATCH},
        {"conversation_id": "ghost", "project_id": R_PRN},
        {"conversation_id": "u-gdn", "project_id": "g-p-ghost"},
        {"project_id": R_PRN},
        {"conversation_id": "u-fin", "project_id": R_PRN, "group": 5},
        ["not", "an", "object"],
    ]
    p = tmp_path / "labels.jsonl"
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\n{broken json\n\n", encoding="utf-8")
    out = import_labels(db, p, dataset="bench")
    assert out["imported"] == 3 and out["skipped"] == 6
    assert any(e.startswith("line 4:") and "unknown conversation" in e for e in out["errors"])
    assert all("ghost" not in e for e in out["errors"])  # no content echoed
    rows = {r["conversation_id"]: r for r in db.query("SELECT * FROM labels WHERE dataset = 'bench'")}
    assert rows["u-prn"]["group_key"] == "grp-1" and rows["u-prn"]["source"] == "import"
    assert rows["u-none"]["project_id"] is None and rows["u-car"]["project_id"] is None


# --------------------------------------------------------------------------- gate


def test_gate_closed_without_evaluation(db, settings):
    st = release_gate_status(db, settings)
    no_cal = "no active calibrator: confidence scores are uncalibrated"
    assert st == {"open": False, "reasons": [NO_RUN_REASON, no_cal]}


def test_gate_open_and_reasons_follow_current_settings(db, settings):
    record_classification_run(db, pipeline_fp())
    run_id = open_gate(db)
    assert release_gate_status(db, settings) == {"open": True, "reasons": []}
    rep = gate_report(db, settings)
    assert rep["evaluation_run_id"] == run_id and rep["heldout_labels"] == 500
    settings.organizer.calibration.max_ece = 0.001
    settings.organizer.calibration.min_heldout_labels = 1000
    settings.organizer.calibration.min_auto_move_precision = 0.999
    reasons = release_gate_status(db, settings)["reasons"]
    assert "only 500 human-reviewed held-out labels; need 1000" in reasons
    assert any(r.startswith("expected calibration error 0.010 is above the maximum 0.001") for r in reasons)
    assert any("auto-move precision 99.5% (300 held-out moves, 95% CI 98.0%-99.9%)" in r for r in reasons)


def test_gate_requires_calibrator_from_latest_run(db, settings):
    record_classification_run(db, pipeline_fp())
    open_gate(db)
    open_gate(db)  # newer run activates its own calibrator
    assert release_gate_status(db, settings)["open"]
    with db.tx() as c:
        c.execute("UPDATE calibrators SET evaluation_run_id = 'other'")
    st = release_gate_status(db, settings)
    assert not st["open"] and "not validated by the latest evaluation run" in st["reasons"][0]


# --------------------------------------------------------------------------- evaluation runner


def _synthetic(db, n: int, *, good_frac: float = 0.5) -> None:
    """n labelled, classified conversations: confident correct predictions and weak wrong ones."""
    upsert_project(db, "g-p-x", "X")
    upsert_project(db, "g-p-y", "Y")
    run_id = record_classification_run(db, pipeline_fp(HEURISTIC_MODEL))
    for i in range(n):
        cid = f"s{i:04d}"
        insert_simple_conversation(db, cid, f"t{i}", None, [("user", f"m{i}")])
        good = i < n * good_frac
        raw = 0.95 if good else 0.3
        res = ClassificationResult(
            conversation_id=cid, current_project_id=None, target_project_id="g-p-x",
            raw_score=raw, calibrated_confidence=None, runner_up_project_id=NO_MATCH, runner_up_confidence=0.05,
            candidates=[Candidate(project_id="g-p-x", combined_score=raw),
                        Candidate(project_id=NO_MATCH, combined_score=0.05),
                        Candidate(project_id="g-p-y", combined_score=0.01)],
            verification_status=VerificationStatus.PASS, decision=Decision.REVIEW,
            content_hash=db.scalar("SELECT content_hash FROM conversations WHERE id = ?", (cid,)),
        )
        write_result(db, run_id, res)
        upsert_label(db, cid, "g-p-x" if good else "g-p-y", source="review", group_key=f"grp{i // 2}")


def test_evaluation_with_too_few_labels_keeps_gate_closed(db, settings):
    _synthetic(db, 20)
    run_id = run_evaluation(db, settings)
    row = db.one("SELECT * FROM evaluation_runs WHERE id = ?", (run_id,))
    assert row["gate_passed"] == 0
    metrics = json.loads(row["metrics"])
    split = json.loads(row["split"])
    assert split["train"] == 0 and split["calibration"] + split["test"] == 20
    assert metrics["n"] == split["test"]
    reasons = json.loads(row["gate_reasons"])
    assert f"only {split['test']} human-reviewed held-out labels; need 200" in reasons
    assert load_active(db) is None
    assert db.scalar("SELECT COUNT(*) FROM calibrators WHERE evaluation_run_id = ?", (run_id,)) == 2
    st = release_gate_status(db, settings)
    assert not st["open"] and st["reasons"][0].startswith("only ")
    assert len(json.loads(row["reliability"])) == 10


def test_evaluation_passing_opens_gate_and_pipeline_calibrates(db, settings):
    settings.organizer.calibration.min_heldout_labels = 50
    _synthetic(db, 300)
    run_id = run_evaluation(db, settings)
    row = db.one("SELECT * FROM evaluation_runs WHERE id = ?", (run_id,))
    metrics = json.loads(row["metrics"])
    assert row["gate_passed"] == 1, json.loads(row["gate_reasons"])
    assert metrics["confidence_basis"] == "calibrated" and metrics["method"] in ("platt", "isotonic")
    assert metrics["precision_auto"] == 1.0 and metrics["ece"] <= 0.05
    assert metrics["top1"] == pytest.approx(metrics["accuracy"])
    active = load_active(db)
    assert active is not None and active.method == metrics["method"]
    cfg = json.loads(row["config"])
    assert cfg["calibrator_ids"][metrics["method"]] == active.id
    assert release_gate_status(db, settings) == {"open": True, "reasons": []}

    # with the gate open the pipeline fills calibrated confidence
    seed_rich(db)
    run_classification(db, settings, None, HashingEmbedder(), conversation_ids=["u-prn"])
    r = latest_result(db, "u-prn")
    assert r.calibrated_confidence is not None and r.calibrator_id == active.id
    assert r.decision != Decision.AUTO_MOVE  # offline: verification SKIPPED

    # a later failing evaluation deactivates it again
    settings.organizer.calibration.min_heldout_labels = 10_000
    run_evaluation(db, settings)
    assert load_active(db) is None and not release_gate_status(db, settings)["open"]


def test_weak_labels_never_reach_held_out(db, settings):
    _synthetic(db, 40)
    crun = db.scalar("SELECT id FROM classification_runs")
    for i in range(40, 60):
        cid = f"w{i}"
        insert_simple_conversation(db, cid, "w", "g-p-x", [("user", "w")])
        write_result(db, crun, ClassificationResult(
            conversation_id=cid, current_project_id="g-p-x", target_project_id="g-p-x", raw_score=0.9,
            calibrated_confidence=None, content_hash=db.scalar("SELECT content_hash FROM conversations "
                                                               "WHERE id = ?", (cid,))))
        upsert_label(db, cid, "g-p-x", source="weak_membership", group_key=cid)
    # a weak label in a group that has human labels is dropped, not trained on
    upsert_label(db, "s0001", "g-p-x", source="weak_membership", group_key="grp0")
    run_id = run_evaluation(db, settings)
    metrics = json.loads(db.scalar("SELECT metrics FROM evaluation_runs WHERE id = ?", (run_id,)))
    assert metrics["n_labels_weak"] == 20  # s0001 also has a human label, which wins
    assert metrics["n_train"] == 20
    assert metrics["n_calibration"] + metrics["n_test"] == 40


def test_evaluation_without_labels(db, settings):
    run_id = run_evaluation(db, settings)
    row = db.one("SELECT * FROM evaluation_runs WHERE id = ?", (run_id,))
    reasons = json.loads(row["gate_reasons"])
    assert row["gate_passed"] == 0
    assert any("no calibrator could be fitted" in r for r in reasons)
    assert json.loads(row["metrics"])["confidence_basis"] == "raw"


def test_select_method_needs_enough_data(db, settings):
    assert select_method([])[0] == "platt"


def test_accept_is_refused_for_a_failed_classification(db, settings):
    seed_rich(db)
    write_result(db, None, ClassificationResult(
        conversation_id="u-prn", current_project_id=None, target_project_id=None, calibrated_confidence=None,
        decision=Decision.BLOCKED, decision_reasons=[f"{ERROR_NOTE} (RuntimeError)"],
        content_hash=db.scalar("SELECT content_hash FROM conversations WHERE id = 'u-prn'")))
    with pytest.raises(ValueError, match="failed"):
        submit_review(db, "u-prn", "accept", reviewer="x")
    assert submit_review(db, "u-prn", "choose", project_id=R_PRN, reviewer="x")["label_id"]


def test_label_stats(reviewed):
    db, _ = reviewed
    submit_review(db, "u-prn", "accept", reviewer="x")
    upsert_label(db, "u-prn", R_PRN, source="import")
    upsert_label(db, "r-rprn-0", R_PRN, source="weak_membership")
    st = label_stats(db)
    assert st == {"total": 3, "by_source": {"import": 1, "review": 1, "weak_membership": 1}, "human": 1}
