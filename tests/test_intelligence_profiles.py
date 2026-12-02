"""intelligence/project_profiler: frozen-snapshot profiles, versioning, outliers and the LLM purpose."""

from __future__ import annotations

import re

import pytest
from conftest import EMPTY, FIN, HOME, P3D, PRX
from intelligence_scenarios import (
    APT,
    OTHER_TOPICS,
    add_second_home_project,
    make_snapshot,
    prepare,
)
from organizer.indexing.vector_store import VectorStore
from organizer.intelligence.evidence import frozen_membership
from organizer.intelligence.project_profiler import build_profiles, load_profile
from organizer.llm.embeddings import HashingEmbedder
from organizer.llm.fake import FakeLLM
from organizer.llm.prompts import UNTRUSTED_RULES
from organizer.storage.db import loads, utcnow
from organizer.storage.repo import insert_simple_conversation, upsert_project


@pytest.fixture
def emb() -> HashingEmbedder:
    return HashingEmbedder()


def _by_id(profiles):
    return {p.project_id: p for p in profiles}


async def test_seeded_profiles(seeded_db, emb):
    progress: list[float] = []
    await prepare(seeded_db, emb, profiles=False)
    profiles = _by_id(await build_profiles(seeded_db, None, emb, progress=lambda f, m: progress.append(f)))
    assert set(profiles) == {FIN, P3D, PRX, HOME, EMPTY}
    assert progress[-1] == 1.0

    empty = profiles[EMPTY]
    assert empty.is_empty and not empty.is_ambiguous
    assert empty.profile_confidence == 0.0 and empty.purpose is None and empty.conversation_count == 0
    assert empty.primary_topics == [] and empty.representative_conversation_ids == []

    fin = profiles[FIN]
    assert fin.conversation_count == 3 and not fin.is_empty and not fin.is_ambiguous
    assert fin.primary_topics[0] == "RSU" and "budget" in fin.primary_topics
    assert "RSU" in fin.unique_entities
    assert set(fin.representative_conversation_ids) <= {"c-fin-1", "c-fin-2", "c-fin-3"}
    assert 0 < fin.profile_confidence < 1 and fin.method == "heuristic"
    assert fin.purpose and "RSU" in fin.purpose
    assert fin.profile_version == 1 and fin.snapshot_id is None

    # unnamed project: name stays unknown; its two members (one Hebrew, one English) share no evidence
    # under the hashing embedder, so the profile is flagged ambiguous instead of guessed.
    home = profiles[HOME]
    assert not home.name_known and home.current_name.startswith("Project ")
    assert home.conversation_count == 2 and home.is_ambiguous

    # code names surface as unique entities
    assert "ProjectX" in profiles[PRX].unique_entities or "ProjectX AI" in profiles[PRX].unique_entities

    # stored: semantic_profile JSON (+stats), confidence, centroid vectors for non-empty projects
    row = seeded_db.one("SELECT semantic_profile, profile_confidence, profile_version FROM projects WHERE id = ?",
                        (FIN,))
    stored = loads(row["semantic_profile"])
    assert stored["project_id"] == FIN and stored["stats"]["linked_share"] == 1.0
    assert row["profile_confidence"] == fin.profile_confidence and row["profile_version"] == 1
    assert load_profile(seeded_db, FIN) == fin
    assert load_profile(seeded_db, "missing") is None
    vecs = VectorStore(seeded_db).get_many("project", list(profiles), model=emb.model_id)
    assert set(vecs) == {FIN, P3D, PRX, HOME}
    assert seeded_db.scalar("SELECT COUNT(*) FROM audit_log WHERE action = 'profiles_built'") == 1


async def test_profiles_work_without_prior_analysis_or_embedding(seeded_db, emb):
    profiles = _by_id(await build_profiles(seeded_db, None, emb))
    assert profiles[FIN].conversation_count == 3 and "RSU" in profiles[FIN].primary_topics
    # vectors for members were embedded on demand; analysis was not written
    assert seeded_db.scalar("SELECT COUNT(*) FROM conversations WHERE analyzed_hash IS NOT NULL") == 0
    assert seeded_db.scalar("SELECT COUNT(*) FROM embeddings WHERE owner_type = 'conversation'") == 9


async def test_version_bumps_only_on_change(seeded_db, emb):
    await prepare(seeded_db, emb)
    again = _by_id(await build_profiles(seeded_db, None, emb))
    assert all(p.profile_version == 1 for p in again.values())
    assert seeded_db.scalar("SELECT COUNT(*) FROM project_profiles") == 5

    insert_simple_conversation(seeded_db, "c-fin-4", "RSU sale", FIN, [
        ("user", "Should I sell my RSU shares right after vesting to diversify?"),
        ("assistant", "Selling at vesting avoids extra capital gains and reduces concentration risk.")])
    await prepare(seeded_db, emb, profiles=False)
    third = _by_id(await build_profiles(seeded_db, None, emb))
    assert third[FIN].profile_version == 2 and third[FIN].conversation_count == 4
    assert third[P3D].profile_version == 1 and third[EMPTY].profile_version == 1
    versions = [r[0] for r in seeded_db.query(
        "SELECT version FROM project_profiles WHERE project_id = ? ORDER BY version", (FIN,))]
    assert versions == [1, 2]
    assert loads(seeded_db.scalar("SELECT profile FROM project_profiles WHERE project_id = ? AND version = 1",
                                  (FIN,)))["conversation_count"] == 3


async def test_suggested_name_change_does_not_bump(seeded_db, emb):
    await prepare(seeded_db, emb)
    with seeded_db.tx() as c:
        c.execute("UPDATE projects SET suggested_name = 'Finance – RSU' WHERE id = ?", (FIN,))
    p = _by_id(await build_profiles(seeded_db, None, emb))[FIN]
    assert p.profile_version == 1 and p.suggested_name == "Finance – RSU"


async def test_frozen_snapshot_membership(seeded_db, emb):
    db = seeded_db
    make_snapshot(db, "snap-1", created_at="2026-01-01T00:00:00Z")
    # after the snapshot, a conversation is moved live: the profile must not learn from it yet
    with db.tx() as c:
        c.execute("UPDATE conversations SET current_project_id = ? WHERE id = 'c-un-1'", (FIN,))
    profiles = _by_id(await build_profiles(db, None, emb))
    assert profiles[FIN].conversation_count == 3 and profiles[FIN].snapshot_id == "snap-1"
    assert db.scalar("SELECT snapshot_id FROM project_profiles WHERE project_id = ?", (FIN,)) == "snap-1"

    make_snapshot(db, "snap-2", created_at="2026-02-01T00:00:00Z")
    assert _by_id(await build_profiles(db, None, emb))[FIN].conversation_count == 4
    # an explicit older snapshot is honoured
    assert _by_id(await build_profiles(db, None, emb, snapshot_id="snap-1"))[FIN].conversation_count == 3
    with pytest.raises(ValueError):
        await build_profiles(db, None, emb, snapshot_id="nope")


def _applied_move(db, conv_id, project_id, confidence):
    with db.tx() as c:
        c.execute("UPDATE conversations SET current_project_id = ?, membership_source = 'applied', "
                  "membership_known = 1 WHERE id = ?", (project_id, conv_id))
        c.execute("INSERT INTO classification_results (id, conversation_id, target_project_id, confidence, "
                  "verification_status, decision, content_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
                  (f"r-{conv_id}-{confidence}", conv_id, project_id, confidence, "PASS", "REVIEW", "h", utcnow()))


async def test_low_confidence_applied_moves_are_excluded(seeded_db, emb):
    db = seeded_db
    _applied_move(db, "c-un-1", FIN, 0.75)
    m = frozen_membership(db)
    assert "c-un-1" not in m.by_project[FIN] and "c-un-1" in m.excluded
    assert _by_id(await build_profiles(db, None, emb))[FIN].conversation_count == 3

    _applied_move(db, "c-un-1", FIN, 0.95)  # a calibrated, high-confidence move is trusted
    assert "c-un-1" in frozen_membership(db).by_project[FIN]

    _applied_move(db, "c-un-2", P3D, 0.5)
    with db.tx() as c:  # ... and so is a human decision
        c.execute("INSERT INTO review_decisions (id, conversation_id, action, chosen_project_id, reviewer, "
                  "created_at) VALUES ('rd1', 'c-un-2', 'choose', ?, 'tester', ?)", (P3D, utcnow()))
    assert "c-un-2" in frozen_membership(db).by_project[P3D]




async def test_outliers_and_representatives(db, emb):
    pid = "g-p-3dpbig000000000000000000000000"
    upsert_project(db, pid, "Printing")
    for i in range(6):
        insert_simple_conversation(db, f"c-p{i}", f"Printer filament issue {i}", pid, [
            ("user", f"My Bambu printer has a PLA filament jam in the extruder nozzle, attempt {i}"),
            ("assistant", "Heat the nozzle, retract the filament and clean the extruder gears.")])
    insert_simple_conversation(db, "c-odd", "Festival volunteering", pid, [
        ("user", "How do I register for the Jerusalem film festival volunteer program?"),
        ("assistant", "Registration opens on the festival website in May.")])
    for i, (q, a) in enumerate(OTHER_TOPICS):  # an unrelated, varied corpus so the baseline is meaningful
        insert_simple_conversation(db, f"c-x{i}", q[:20], None, [("user", q), ("assistant", a)])
    p = (await prepare(db, emb))[0]
    assert p.project_id == pid and p.conversation_count == 7
    assert p.outlier_conversation_ids == ["c-odd"]
    assert "c-odd" not in p.representative_conversation_ids and len(p.representative_conversation_ids) == 3
    assert not p.is_ambiguous and "filament" in [t.lower() for t in p.primary_topics]


async def test_excluded_topics_come_from_neighbours(seeded_db, emb):
    add_second_home_project(seeded_db)
    profiles = _by_id(await prepare(seeded_db, emb))
    apt, home = profiles[APT], profiles[HOME]
    assert not home.is_ambiguous  # the third, English conversation links the unnamed project together
    assert apt.excluded_topics, "neighbouring home project should contribute exclusions"
    own = {t.lower() for t in apt.primary_topics}
    assert not own & {t.lower() for t in apt.excluded_topics}
    assert set(apt.excluded_topics) <= set(home.primary_topics)
    assert profiles[P3D].excluded_topics == []  # no close neighbour


async def test_aliases_in_profile(seeded_db, emb):
    with seeded_db.tx() as c:
        c.execute("INSERT INTO project_aliases (project_id, alias, source, created_at) VALUES (?,?,?,?)",
                  (PRX, "AI asset scanner", "user", utcnow()))
    p = _by_id(await build_profiles(seeded_db, None, emb))[PRX]
    assert p.aliases == ["AI asset scanner"]


# --------------------------------------------------------------------------- LLM purpose


def _profile_handler(valid: bool):
    def handler(purpose, messages, schema):
        assert purpose == "profile_project"
        ids = re.findall(r'"id": "(c-[\w-]+)"', messages[-1]["content"])
        return {
            "purpose": "Personal investing: RSU vesting, capital gains tax and household budgeting.",
            "primary_topics": ["RSU taxation", "quantum physics", "household budget"],
            "evidence_conversation_ids": (ids[:2] if valid else []) + ["c-un-3", "made-up"],
        }
    return handler


async def test_llm_purpose_grounded(seeded_db, emb):
    await prepare(seeded_db, emb, profiles=False)
    llm = FakeLLM(_profile_handler(valid=True))
    profiles = _by_id(await build_profiles(seeded_db, llm, emb))
    fin = profiles[FIN]
    assert fin.method == "llm" and fin.purpose.startswith("Personal investing")
    assert "RSU taxation" in fin.primary_topics and "household budget" in fin.primary_topics
    assert "quantum physics" not in fin.primary_topics  # not grounded in the members' text
    assert profiles[EMPTY].method == "heuristic" and profiles[EMPTY].purpose is None
    assert len(llm.calls) == 4  # no call for the empty project
    for _, msgs in llm.calls:
        assert UNTRUSTED_RULES in msgs[0]["content"]
        assert re.search(r"<untrusted-conversations-[0-9a-f]+>", msgs[1]["content"])
    home_prompt = next(m[1]["content"] for _, m in llm.calls if "unknown: the export has no project names" in
                       m[1]["content"])
    assert "Project hom" not in home_prompt


async def test_llm_purpose_without_valid_evidence_rejected(seeded_db, emb):
    await prepare(seeded_db, emb, profiles=False)
    profiles = _by_id(await build_profiles(seeded_db, FakeLLM(_profile_handler(valid=False)), emb))
    assert profiles[FIN].method == "heuristic"
    assert profiles[FIN].purpose.startswith("Conversations about")


async def test_llm_failure_keeps_heuristic(seeded_db, emb):
    profiles = _by_id(await build_profiles(seeded_db, FakeLLM(lambda p, m, s: {"nope": 1}), emb))
    assert all(p.method == "heuristic" for p in profiles.values())
