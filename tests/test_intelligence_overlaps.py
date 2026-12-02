"""intelligence/overlap_detector: duplicate / parent-child / overlapping projects, never merged."""

from __future__ import annotations

import re

import pytest
from conftest import EMPTY, HOME
from intelligence_scenarios import APT, OTHER_TOPICS, add_second_home_project, prepare
from organizer.intelligence.overlap_detector import classify_pair, detect_overlaps
from organizer.llm.embeddings import HashingEmbedder
from organizer.llm.fake import FakeLLM
from organizer.llm.prompts import UNTRUSTED_RULES
from organizer.storage.db import loads
from organizer.storage.repo import insert_simple_conversation, upsert_project

A = "g-p-aaa00000000000000000000000000010"
B = "g-p-bbb00000000000000000000000000011"
PRINTING = [
    ("PLA filament jam in the Bambu extruder", "Heat the nozzle and retract the PLA filament."),
    ("PETG stringing on the Bambu printer", "Lower the nozzle temperature and tune retraction for PETG."),
    ("First layer not sticking on the PEI bed", "Clean the PEI bed and calibrate the first layer height."),
    ("Nozzle clog with PLA filament on Bambu", "Do a cold pull to clear the PLA filament from the nozzle."),
    ("Bambu printer bed leveling and first layer", "Run auto bed leveling before the first layer."),
    ("Best PETG filament temperature for Bambu", "Use 240C nozzle and 80C bed for PETG filament."),
]


@pytest.fixture
def emb() -> HashingEmbedder:
    return HashingEmbedder()


def _pair(reports, a, b):
    return next((r for r in reports if {r.project_a, r.project_b} == {a, b}), None)


def _add_printing_projects(db, *, child: bool) -> None:
    for i, (q, a) in enumerate(OTHER_TOPICS):
        insert_simple_conversation(db, f"c-x{i}", q[:20], None, [("user", q), ("assistant", a)])
    upsert_project(db, A, "3D printing")
    upsert_project(db, B, "Filament")
    a_convs = PRINTING if child else PRINTING[:3]
    b_convs = [PRINTING[0], PRINTING[3]] if child else PRINTING[:3]
    for i, (q, a) in enumerate(a_convs):
        insert_simple_conversation(db, f"c-a{i}", q, A, [("user", q), ("assistant", a)])
    for i, (q, a) in enumerate(b_convs):
        insert_simple_conversation(db, f"c-b{i}", q, B, [("user", q + " again"), ("assistant", a)])


def test_classify_pair_rules():
    assert classify_pair(0.9, 0.2, 0.5, 0.0, False) == "duplicate"
    assert classify_pair(0.9, 0.5, 0.0, 0.0, False) == "duplicate"
    assert classify_pair(0.9, 0.1, 0.1, 0.0, False) == "overlapping"   # similar but nothing shared
    assert classify_pair(0.3, 0.2, 0.0, 0.0, True) == "parent_child"
    assert classify_pair(0.1, 0.0, 0.0, 0.0, True) == "distinct"       # containment alone is not enough
    assert classify_pair(0.1, 0.3, 0.0, 0.0, False) == "overlapping"
    assert classify_pair(0.1, 0.0, 0.0, 0.3, False) == "overlapping"
    assert classify_pair(0.1, 0.1, 0.1, 0.1, False) == "distinct"


async def test_distinct_seeded_projects_have_no_overlaps(seeded_db, emb):
    await prepare(seeded_db, emb)
    assert await detect_overlaps(seeded_db, None, emb) == []
    assert seeded_db.scalar("SELECT COUNT(*) FROM overlaps") == 0
    assert seeded_db.scalar("SELECT COUNT(*) FROM audit_log WHERE action = 'overlaps_detected'") == 1


async def test_two_home_projects_detected(seeded_db, emb):
    add_second_home_project(seeded_db)
    await prepare(seeded_db, emb)
    reports = await detect_overlaps(seeded_db, None, emb)
    home = _pair(reports, APT, HOME)
    assert home is not None and home.relation in ("overlapping", "duplicate")
    ev = home.evidence
    assert {"apartment", "Tel Aviv"} <= set(ev["shared_topics"]) and "Tel Aviv" in ev["shared_entities"]
    assert ev["cross_conversation_ids"] and ev["method"] == "heuristic"
    assert "Apartment hunting" in home.suggestion and "(name unknown)" in home.suggestion
    assert "Nothing is merged or moved automatically" in home.suggestion
    assert all(EMPTY not in (r.project_a, r.project_b) for r in reports)
    row = seeded_db.one("SELECT * FROM overlaps WHERE is_latest = 1 AND relation = ?", (home.relation,))
    assert {row["project_a"], row["project_b"]} == {APT, HOME} and loads(row["evidence"])["similarity"] == home.similarity
    # nothing was merged / moved / renamed
    assert seeded_db.scalar("SELECT COUNT(*) FROM conversations WHERE current_project_id = ?", (APT,)) == 2
    assert seeded_db.scalar("SELECT COUNT(*) FROM operations") == 0


async def test_rerun_rotates_is_latest(seeded_db, emb):
    add_second_home_project(seeded_db)
    await prepare(seeded_db, emb)
    first = await detect_overlaps(seeded_db, None, emb)
    second = await detect_overlaps(seeded_db, None, emb)
    assert len(first) == len(second) >= 1
    assert seeded_db.scalar("SELECT COUNT(*) FROM overlaps WHERE is_latest = 1") == len(second)
    assert seeded_db.scalar("SELECT COUNT(*) FROM overlaps WHERE is_latest = 0") == len(first)


async def test_duplicate_projects(db, emb):
    _add_printing_projects(db, child=False)
    await prepare(db, emb)
    r = _pair(await detect_overlaps(db, None, emb), A, B)
    assert r is not None and r.relation == "duplicate" and r.similarity >= 0.6
    assert "duplicates" in r.suggestion


async def test_parent_child_projects(db, emb):
    _add_printing_projects(db, child=True)
    await prepare(db, emb)
    r = _pair(await detect_overlaps(db, None, emb), A, B)
    assert r is not None and r.relation == "parent_child"
    assert r.evidence["parent"] == A and r.evidence["subset"] is True
    assert "'Filament' looks like a sub-theme of '3D printing'" in r.suggestion


async def test_llm_writes_only_the_suggestion(seeded_db, emb):
    add_second_home_project(seeded_db)
    await prepare(seeded_db, emb)

    def handler(purpose, messages, schema):
        assert purpose == "overlap_suggestion"
        return {"suggestion": "Use 'Apartment hunting' for legal checks and the other for mortgage approval.",
                "relation": "duplicate"}

    llm = FakeLLM(handler)
    r = _pair(await detect_overlaps(seeded_db, llm, emb), APT, HOME)
    assert r.suggestion.startswith("Use 'Apartment hunting'") and r.evidence["method"] == "llm"
    assert r.relation == "overlapping"  # relation stays deterministic whatever the model says
    system, user = llm.calls[0][1][0]["content"], llm.calls[0][1][1]["content"]
    assert UNTRUSTED_RULES in system and re.search(r"<untrusted-profiles-[0-9a-f]+>", user)

    failing = FakeLLM(lambda p, m, s: {"no": "suggestion"})
    r2 = _pair(await detect_overlaps(seeded_db, failing, emb), APT, HOME)
    assert r2.evidence["method"] == "heuristic" and "Nothing is merged" in r2.suggestion
