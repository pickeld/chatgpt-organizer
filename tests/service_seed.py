"""Seed helpers for the service-layer tests: synthetic results, proposals, overlaps, plans, operations."""

from __future__ import annotations

from pathlib import Path

from conftest import EMPTY, FIN, HOME, P3D, PRX, seed
from organizer.config import Settings
from organizer.storage.db import Database, dumps, open_db

T0 = "2026-02-01T10:00:00Z"
T1 = "2026-02-02T10:00:00Z"


def add_result(db: Database, conv_id: str, target: str | None, decision: str, *, raw: float,
               conf: float | None = None, runner_up: str | None = None, ru_conf: float | None = None,
               created_at: str = T1, is_latest: int = 1, rid: str | None = None) -> str:
    cur = db.one("SELECT current_project_id, content_hash FROM conversations WHERE id = ?", (conv_id,))
    rid = rid or f"r-{conv_id}-{created_at}"
    cands = [{"project_id": target or "NO_MATCH", "combined_score": raw, "retrieval_score": raw, "features": {}},
             {"project_id": runner_up or "NO_MATCH", "combined_score": ru_conf or 0.1, "retrieval_score": 0.1,
              "features": {}}]
    with db.tx() as c:
        c.execute(
            "INSERT INTO classification_results (id, run_id, conversation_id, current_project_id, target_project_id, "
            "raw_score, confidence, runner_up_project_id, runner_up_confidence, candidates, features, evidence, "
            "contradictions, reasoning_summary, verification_status, verifier_notes, decision, decision_reasons, "
            "model_version, profile_version, calibrator_id, content_hash, is_latest, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, "run-1", conv_id, cur["current_project_id"], target, raw, conf, runner_up, ru_conf, dumps(cands),
             dumps({}), dumps([{"message_id": f"{conv_id}-m0", "reason": "mentions the topic"}]), dumps([]),
             "heuristic", "SKIPPED", "", decision, dumps(["calibration not validated"]), "heuristic", 1, None,
             cur["content_hash"], is_latest, created_at),
        )
    return rid


def seed_all(db: Database) -> None:
    """The conftest scenario plus classification results and downstream artefacts."""
    seed(db)
    with db.tx() as c:
        c.execute("UPDATE conversations SET language = 'he' WHERE id IN ('c-fin-2', 'c-3d-2', 'c-hom-1')")
        c.execute("UPDATE conversations SET language = 'mixed' WHERE id = 'c-un-5'")
        c.execute("UPDATE conversations SET language = 'en' WHERE language IS NULL AND id != 'c-un-4'")
        c.execute("UPDATE conversations SET analyzed_hash = content_hash, summary = 'Summary of ' || title")
        c.execute("INSERT INTO classification_runs (id, started_at, finished_at, status) "
                  "VALUES ('run-1', ?, ?, 'succeeded')", (T0, T1))
        c.execute("UPDATE projects SET semantic_profile = ?, profile_version = 1 WHERE id = ?",
                  (dumps({"project_id": FIN, "current_name": "Finance", "purpose": "Personal finance",
                          "primary_topics": ["RSU", "tax"], "representative_conversation_ids": ["c-fin-1"],
                          "outlier_conversation_ids": ["c-fin-3"], "is_ambiguous": False}), FIN))
    # already correct (in project)
    for cid, pid in (("c-fin-1", FIN), ("c-fin-2", FIN), ("c-3d-1", P3D), ("c-prx-1", PRX)):
        add_result(db, cid, pid, "ALREADY_CORRECT", raw=0.82)
    # unassigned: two for review, one no match, one no change
    add_result(db, "c-un-1", FIN, "REVIEW", raw=0.78, runner_up=PRX, ru_conf=0.2)
    add_result(db, "c-un-2", P3D, "REVIEW", raw=0.74, runner_up=FIN, ru_conf=0.1)
    add_result(db, "c-un-3", None, "NO_MATCH", raw=0.31)
    add_result(db, "c-un-4", PRX, "NO_CHANGE", raw=0.12)
    # an older, superseded result for c-un-1
    add_result(db, "c-un-1", PRX, "NO_CHANGE", raw=0.4, created_at=T0, is_latest=0)

    with db.tx() as c:
        c.execute("INSERT INTO name_proposals (id, project_id, current_name, proposed_name, confidence, evidence, "
                  "rationale, status, blocked_reasons, profile_version, created_at, is_latest) "
                  "VALUES ('np1', ?, 'Finance', 'Personal Finance & Investments', 0.8, '[]', 'broader', 'review', "
                  "'[]', 1, ?, 1)", (FIN, T1))
        c.execute("INSERT INTO name_proposals (id, project_id, current_name, proposed_name, confidence, evidence, "
                  "rationale, status, blocked_reasons, profile_version, created_at, is_latest) "
                  "VALUES ('np2', ?, 'Misc', NULL, 0.2, '[]', 'empty project', 'keep', '[]', 1, ?, 1)", (EMPTY, T1))
        c.execute("INSERT INTO overlaps (id, project_a, project_b, similarity, relation, suggestion, evidence, "
                  "created_at, is_latest) VALUES ('ov1', ?, ?, 0.71, 'overlapping', 'clarify boundaries', '{}', ?, 1)",
                  (FIN, HOME, T1))
        c.execute("INSERT INTO plans (id, created_at, mode, status, snapshot_id, summary, config) "
                  "VALUES ('plan-1', ?, 'dry_run', 'ready', NULL, ?, '{}')", (T1, dumps({"moves": 1, "renames": 1})))
        c.execute("INSERT INTO plan_items (id, plan_id, seq, kind, entity_id, from_value, to_value, confidence, "
                  "result_id, reason, evidence, idempotency_key, deep_link, status) VALUES "
                  "('pi-1', 'plan-1', 1, 'move', 'c-un-1', NULL, ?, 0.78, NULL, '=cmd|calc', '[]', 'k1', "
                  "'https://chatgpt.com/c/c-un-1', 'pending')", (FIN,))
        c.execute("INSERT INTO plan_items (id, plan_id, seq, kind, entity_id, from_value, to_value, confidence, "
                  "result_id, reason, evidence, idempotency_key, deep_link, status) VALUES "
                  "('pi-2', 'plan-1', 2, 'rename', ?, 'Finance', 'Personal Finance & Investments', 0.8, NULL, "
                  "'approved', '[]', 'k2', NULL, 'marked_applied')", (FIN,))
        c.execute("INSERT INTO operations (id, idempotency_key, plan_item_id, operation_type, entity_id, adapter, "
                  "previous_state, new_state, status, rollback_status, error, created_at) VALUES "
                  "('op-1', 'k1', 'pi-1', 'move_conversation', 'c-un-1', 'manual', '{\"project_id\": null}', "
                  "?, 'failed', NULL, 'boom', ?)", (dumps({"project_id": FIN}), T1))
        c.execute("INSERT INTO imports (id, source_name, source_sha256, imported_at, status, snapshot_id, stats, "
                  "missing_fields, error) VALUES ('imp-1', 'export.zip', 'abc', ?, 'succeeded', NULL, '{}', '{}', NULL)",
                  (T1,))
        c.execute("INSERT INTO labels (id, conversation_id, project_id, source, dataset, created_at) "
                  "VALUES ('l1', 'c-fin-1', ?, 'review', 'default', ?)", (FIN, T1))
    db.audit("cli", "test.one", "conversation", "c-fin-1", {"a": 1})
    db.audit("cli", "test.two", None, None, {})


def seeded_settings(tmp_path: Path) -> Settings:
    s = Settings(data_dir=tmp_path / "data")
    s.auth.disabled = True
    s.scheduler_enabled = False
    db = open_db(s.db_path)
    seed_all(db)
    db.close()
    return s
