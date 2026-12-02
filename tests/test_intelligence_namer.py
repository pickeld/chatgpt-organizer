"""intelligence/project_namer: rename rules, code-name preservation, unknown names, collisions, persistence."""

from __future__ import annotations

import re

import pytest
from conftest import EMPTY, FIN, HOME, P3D, PRX
from intelligence_scenarios import add_second_home_project, prepare
from organizer.config import Settings
from organizer.intelligence.project_namer import (
    code_name,
    identity_tokens,
    is_generic,
    normalise_name,
    propose_names,
    spelling_fix,
    topic_phrase,
)
from organizer.llm.embeddings import HashingEmbedder
from organizer.llm.fake import FakeLLM
from organizer.llm.prompts import UNTRUSTED_RULES
from organizer.storage.db import loads
from organizer.storage.repo import insert_simple_conversation, upsert_project

ORION = "g-p-ori00000000000000000000000000007"


@pytest.fixture
def emb() -> HashingEmbedder:
    return HashingEmbedder()


def _by_id(props):
    return {p.project_id: p for p in props}


# --------------------------------------------------------------------------- helpers


def test_name_helpers():
    assert is_generic("Finance") and is_generic("misc") and is_generic("כללי") and is_generic("New project")
    assert not is_generic("3D Printer") and not is_generic("ProjectX") and not is_generic("Apartment hunting")
    assert code_name("Orion") == "Orion" and code_name("ProjectX") == "ProjectX"
    assert code_name("Finance") is None and code_name("3D Printer") is None
    assert code_name("Orion – old purpose") == "Orion"
    assert identity_tokens("3D Printer P1S") == ["3D", "P1S"] and identity_tokens("Finance") == []
    assert normalise_name("  3D-Printer!! ") == normalise_name("3d printer")
    assert spelling_fix("Finanse", {"finance"}) == ("Finance", ["Finanse -> Finance"])
    assert spelling_fix("Orion", {"orbit", "origin"})[1] == []         # nothing one edit away
    assert spelling_fix("Mortage plan", {"mortgage", "mortal"})[0] == "Mortgage plan"
    assert spelling_fix("ProjectX", {"projects"})[1] == []             # identity tokens untouched
    assert topic_phrase(["RSU", "spreadsheet", "מס", "budget"], prefer_script_of="Finance") == "RSU, Spreadsheet & Budget"
    assert topic_phrase(["finance", "budget"], exclude="Finance") == "Budget"
    assert topic_phrase([]) == ""
    assert len(topic_phrase(["a" * 30, "b" * 30, "c" * 30], max_chars=40)) <= 40


# --------------------------------------------------------------------------- heuristic rules


async def test_seeded_heuristic_names(seeded_db, emb):
    await prepare(seeded_db, emb)
    props = _by_id(await propose_names(seeded_db, None, Settings()))
    assert set(props) == {FIN, P3D, PRX, HOME, EMPTY}

    assert props[EMPTY].status == "keep" and props[EMPTY].proposed_name is None
    assert "empty" in props[EMPTY].blocked_reasons[0]
    assert props[HOME].status == "keep" and "ambiguous" in props[HOME].blocked_reasons[0]  # no guesswork

    fin = props[FIN]
    assert fin.status == "review" and fin.proposed_name == "Finance – RSU, Spreadsheet & Budget"
    assert fin.calibrated_confidence is None and 0 < fin.confidence < 1
    assert any("not calibrated" in r for r in fin.blocked_reasons)
    assert any("sharing status unknown" in r for r in fin.blocked_reasons)
    assert any(e.startswith("topic: RSU") for e in fin.evidence)

    for pid in (P3D, PRX):  # specific names / code names are kept by the heuristic
        assert props[pid].status == "keep" and props[pid].proposed_name is None and props[pid].blocked_reasons == []

    suggested = dict(seeded_db.query("SELECT id, suggested_name FROM projects"))
    assert suggested[FIN] == fin.proposed_name and suggested[P3D] is None and suggested[EMPTY] is None
    assert seeded_db.scalar("SELECT COUNT(*) FROM name_proposals WHERE is_latest = 1") == 5
    assert all(p.status != "auto_eligible" for p in props.values())


async def test_unknown_name_gets_suggestion_for_review(seeded_db, emb):
    add_second_home_project(seeded_db)
    await prepare(seeded_db, emb)
    home = _by_id(await propose_names(seeded_db, None, Settings()))[HOME]
    assert home.status == "review" and home.proposed_name
    assert home.blocked_reasons[0].startswith("current name unknown")
    assert "current name unknown" in home.rationale
    assert seeded_db.scalar("SELECT name_known FROM projects WHERE id = ?", (HOME,)) == 0  # never invented


async def test_no_profile_yet(seeded_db):
    props = _by_id(await propose_names(seeded_db, None, Settings()))
    assert all(p.status == "keep" and "no profile" in p.blocked_reasons[0] for p in props.values())


async def test_spelling_fix(seeded_db, emb):
    with seeded_db.tx() as c:
        c.execute("UPDATE projects SET current_name = 'Finanse', original_name = 'Finanse' WHERE id = ?", (FIN,))
    await prepare(seeded_db, emb)
    fin = _by_id(await propose_names(seeded_db, None, Settings()))[FIN]
    assert fin.proposed_name.startswith("Finance – ") and "Finanse -> Finance" in fin.rationale


async def test_shared_project_never_auto(seeded_db, emb):
    with seeded_db.tx() as c:
        c.execute("UPDATE projects SET sharing_status = 'shared' WHERE id = ?", (FIN,))
        c.execute("UPDATE projects SET sharing_status = 'private' WHERE id = ?", (P3D,))
    await prepare(seeded_db, emb)
    fin = _by_id(await propose_names(seeded_db, None, Settings()))[FIN]
    assert fin.status == "review" and any("shared" in r for r in fin.blocked_reasons)


async def test_persistence_idempotent_and_respects_user_decision(seeded_db, emb):
    await prepare(seeded_db, emb)
    await propose_names(seeded_db, None, Settings())
    await propose_names(seeded_db, None, Settings())
    assert seeded_db.scalar("SELECT COUNT(*) FROM name_proposals") == 5
    with seeded_db.tx() as c:
        c.execute("UPDATE name_proposals SET status = 'approved' WHERE project_id = ? AND is_latest = 1", (FIN,))
    fin = _by_id(await propose_names(seeded_db, None, Settings()))[FIN]
    assert fin.status == "approved"
    assert seeded_db.scalar("SELECT COUNT(*) FROM name_proposals WHERE project_id = ?", (FIN,)) == 1
    # a different proposal supersedes the latest row (history is kept)
    with seeded_db.tx() as c:
        c.execute("UPDATE projects SET sharing_status = 'shared' WHERE id = ?", (P3D,))
    llm = FakeLLM(_name_handler({P3D: "3D Printing – Bambu P1S"}))
    p3d = _by_id(await propose_names(seeded_db, llm, Settings()))[P3D]
    assert p3d.proposed_name == "3D Printing – Bambu P1S"
    rows = seeded_db.query("SELECT is_latest, proposed_name FROM name_proposals WHERE project_id = ? "
                           "ORDER BY created_at, is_latest", (P3D,))
    assert [r["is_latest"] for r in rows].count(1) == 1 and len(rows) == 2


# --------------------------------------------------------------------------- LLM path


def _name_handler(names: dict[str, str | None], *, cite: bool = True, confidence: float = 0.99, keep=()):
    def handler(purpose, messages, schema):
        assert purpose == "name_project"
        content = messages[-1]["content"]
        ids = re.findall(r'"id": "(c-[\w-]+)"', content)
        pid = next((p for p in names if any(i in content for i in _members.get(p, []))), None)
        return {
            "descriptive": False, "distinct": True, "concise": True, "faithful": True,
            "keep_current": pid in keep or pid is None,
            "proposed_name": names.get(pid) if pid else None,
            "confidence": confidence,
            "rationale": "model rationale",
            "evidence_conversation_ids": (ids[:1] if cite else []) + ["c-made-up"],
        }
    return handler


_members = {
    FIN: ["c-fin-1", "c-fin-2", "c-fin-3"],
    P3D: ["c-3d-1", "c-3d-2"],
    PRX: ["c-prx-1", "c-prx-2"],
    ORION: ["c-ori-1", "c-ori-2"],
}


async def test_llm_code_name_preserved_as_prefix(seeded_db, emb):
    upsert_project(seeded_db, ORION, "Orion")
    insert_simple_conversation(seeded_db, "c-ori-1", "Orion harness", ORION, [
        ("user", "Orion: design the evaluation harness for our AI coding agents"),
        ("assistant", "The Orion harness runs agent tasks and scores them.")])
    insert_simple_conversation(seeded_db, "c-ori-2", "Orion traces", ORION, [
        ("user", "Orion harness: store agent traces and compare runs"),
        ("assistant", "Keep traces in a table keyed by run id for the Orion harness.")])
    await prepare(seeded_db, emb)
    llm = FakeLLM(_name_handler({PRX: "AI Engineering Intelligence", ORION: "AI agent harness (Orion)"}))
    props = _by_id(await propose_names(seeded_db, llm, Settings()))
    assert props[PRX].proposed_name == "ProjectX – AI Engineering Intelligence"
    assert props[ORION].proposed_name == "Orion – AI agent harness"
    assert props[PRX].status == "review" and props[PRX].calibrated_confidence is None
    assert props[PRX].evidence[0].startswith("conversation: c-prx-")
    assert all("c-made-up" not in e for e in props[PRX].evidence)
    for _, msgs in llm.calls:
        assert UNTRUSTED_RULES in msgs[0]["content"]
        assert re.search(r"<untrusted-name-[0-9a-f]+>", msgs[1]["content"])


async def test_llm_never_auto_and_collisions(seeded_db, emb):
    with seeded_db.tx() as c:
        c.execute("UPDATE projects SET sharing_status = 'private'")
    await prepare(seeded_db, emb)
    llm = FakeLLM(_name_handler({FIN: "3d printer"}, confidence=1.0))
    fin = _by_id(await propose_names(seeded_db, llm, Settings()))[FIN]
    assert fin.status == "review" and fin.calibrated_confidence is None
    assert any("collides with project '3D Printer'" in r for r in fin.blocked_reasons)
    assert not any("sharing" in r for r in fin.blocked_reasons)


async def test_llm_dropping_brand_token_is_rejected(seeded_db, emb):
    await prepare(seeded_db, emb)
    llm = FakeLLM(_name_handler({P3D: "Printing Troubleshooting"}))
    p3d = _by_id(await propose_names(seeded_db, llm, Settings()))[P3D]
    assert p3d.status == "keep" and "dropped brand/code name 3D" in p3d.blocked_reasons[0]


async def test_llm_keep_current(seeded_db, emb):
    await prepare(seeded_db, emb)
    llm = FakeLLM(_name_handler({FIN: None}, keep=(FIN,)))
    fin = _by_id(await propose_names(seeded_db, llm, Settings()))[FIN]
    assert fin.status == "keep" and fin.rationale == "model rationale"
    assert seeded_db.scalar("SELECT suggested_name FROM projects WHERE id = ?", (FIN,)) is None


async def test_llm_without_evidence_or_malformed_uses_heuristic(seeded_db, emb):
    await prepare(seeded_db, emb)
    no_cite = _by_id(await propose_names(seeded_db, FakeLLM(_name_handler({FIN: "Money"}, cite=False)), Settings()))
    assert no_cite[FIN].proposed_name == "Finance – RSU, Spreadsheet & Budget"
    bad = _by_id(await propose_names(seeded_db, FakeLLM(lambda p, m, s: {"confidence": 7}), Settings()))
    assert bad[FIN].proposed_name == "Finance – RSU, Spreadsheet & Budget"


async def test_empty_and_ambiguous_never_sent_to_model(seeded_db, emb):
    await prepare(seeded_db, emb)
    llm = FakeLLM(_name_handler({}))
    props = _by_id(await propose_names(seeded_db, llm, Settings()))
    assert props[EMPTY].status == "keep" and props[HOME].status == "keep"
    prompts = " ".join(m[1]["content"] for _, m in llm.calls)
    assert "c-hom-1" not in prompts and len(llm.calls) == 3


async def test_auto_rename_disabled_reason(seeded_db, emb):
    await prepare(seeded_db, emb)
    s = Settings()
    s.organizer.project_management.auto_rename = False
    fin = _by_id(await propose_names(seeded_db, None, s))[FIN]
    assert "auto_rename is disabled" in fin.blocked_reasons
    stored = seeded_db.one("SELECT * FROM name_proposals WHERE project_id = ? AND is_latest = 1", (FIN,))
    assert loads(stored["blocked_reasons"]) == fin.blocked_reasons and stored["profile_version"] == 1
