from __future__ import annotations

from collections import Counter

import numpy as np
import pytest
from _classification_support import R_CAR, R_FIN, R_GDN, R_PRN, seed_rich
from conftest import FIN, HOME, P3D
from organizer.classification._lexical import (
    LexicalIndex,
    dice,
    entity_overlap,
    term_counts,
    trigram_set,
)
from organizer.classification.candidate_retrieval import (
    RetrievalContext,
    retrieve_candidates,
)
from organizer.classification.scoring import HEURISTIC_FEATURES
from organizer.llm.embeddings import HashingEmbedder
from organizer.models import NO_MATCH, ProjectProfile
from organizer.storage.db import dumps, utcnow
from organizer.storage.repo import insert_simple_conversation, upsert_project


class CountingEmbedder(HashingEmbedder):
    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []

    def embed(self, texts, kind="passage"):
        self.texts += list(texts)
        return super().embed(texts, kind)


@pytest.fixture
def rich_db(db):
    truth = seed_rich(db)
    db.truth = truth  # type: ignore[attr-defined]
    return db


def _store_vector(db, owner_type, owner_id, vec, model, content_hash):
    v = np.asarray(vec, dtype="<f4")
    with db.tx() as c:
        c.execute("INSERT OR REPLACE INTO embeddings (owner_type, owner_id, model, dim, vector, content_hash, "
                  "created_at) VALUES (?,?,?,?,?,?,?)",
                  (owner_type, owner_id, model, v.shape[0], v.tobytes(), content_hash, utcnow()))


def test_always_includes_current_project_and_no_match(seeded_db):
    ctx = RetrievalContext(seeded_db, HashingEmbedder())
    for (cid, current) in seeded_db.query("SELECT id, current_project_id FROM conversations"):
        cands = retrieve_candidates(seeded_db, cid, ctx.embedder, k=1, context=ctx)
        ids = [c.project_id for c in cands]
        assert ids[-1] == NO_MATCH and ids.count(NO_MATCH) == 1
        if current is not None:
            assert current in ids
            assert [c.is_current for c in cands if c.project_id == current] == [True]
        assert sum(c.is_current for c in cands) == (1 if current else 0)


def test_features_are_in_unit_range(seeded_db):
    cands = retrieve_candidates(seeded_db, "c-un-1", HashingEmbedder())
    for c in cands:
        assert 0.0 <= c.retrieval_score <= 1.0
        if c.project_id == NO_MATCH:
            assert c.features == {}
            continue
        assert set(c.features) == set(HEURISTIC_FEATURES)
        assert all(0.0 <= v <= 1.0 for v in c.features.values())


def test_default_k_and_unknown_conversation(seeded_db):
    cands = retrieve_candidates(seeded_db, "c-un-3", HashingEmbedder(), k=2)
    assert 3 <= len(cands) <= 5  # 2 projects (+ close ties), NO_MATCH
    with pytest.raises(LookupError):
        retrieve_candidates(seeded_db, "nope", HashingEmbedder())


def test_inactive_projects_excluded_unless_current(seeded_db):
    with seeded_db.tx() as c:
        c.execute("UPDATE projects SET is_active = 0 WHERE id IN (?, ?)", (FIN, P3D))
    ctx = RetrievalContext(seeded_db, HashingEmbedder())
    un = [c.project_id for c in ctx.candidates("c-un-1", k=10)]
    assert FIN not in un and P3D not in un
    member = [c.project_id for c in ctx.candidates("c-fin-1", k=10)]
    assert FIN in member  # its own (inactive) project stays a candidate
    assert P3D not in member


def test_k_expands_for_close_scores(db):
    upsert_project(db, "g-p-dupa", "Sourdough")
    upsert_project(db, "g-p-dupb", "Sourdough")
    upsert_project(db, "g-p-other", "Chess")
    for i in range(3):
        for pid in ("g-p-dupa", "g-p-dupb"):
            insert_simple_conversation(db, f"{pid}-{i}", "Sourdough starter", pid,
                                       [("user", f"sourdough starter feeding schedule {i}")])
        insert_simple_conversation(db, f"chess-{i}", "Chess opening", "g-p-other",
                                   [("user", f"chess opening theory sicilian {i}")])
    insert_simple_conversation(db, "q", "Sourdough", None, [("user", "my sourdough starter feeding schedule")])
    cands = retrieve_candidates(db, "q", HashingEmbedder(), k=1)
    ids = [c.project_id for c in cands]
    assert {"g-p-dupa", "g-p-dupb"} <= set(ids)  # tie -> expanded beyond k=1
    assert "g-p-other" not in ids


def test_rich_scenario_ranks_the_right_project_first(rich_db):
    ctx = RetrievalContext(rich_db, HashingEmbedder())
    for cid, expected in rich_db.truth.items():
        cands = ctx.candidates(cid)
        best = max((c for c in cands if c.project_id != NO_MATCH), key=lambda c: c.retrieval_score)
        nm = cands[-1]
        if expected == NO_MATCH:
            assert nm.retrieval_score > best.retrieval_score, cid
        else:
            assert best.project_id == expected, cid
            assert best.retrieval_score > nm.retrieval_score, cid


def test_leave_one_out_for_own_project(db):
    upsert_project(db, "g-p-solo", "Alpha")
    upsert_project(db, "g-p-many", "Many")
    insert_simple_conversation(db, "solo-1", "Solo topic", "g-p-solo", [("user", "unique zebra pattern question")])
    for i in range(3):
        insert_simple_conversation(db, f"many-{i}", "Other", "g-p-many", [("user", f"weather forecast {i}")])
    ctx = RetrievalContext(db, HashingEmbedder())
    f = ctx.features("solo-1", "g-p-solo")
    # the only member is the conversation itself: no evidence beyond the (non-substantive) name
    assert f["representative_similarity"] == 0.0
    assert f["unique_entities"] == 0.0


def test_prefers_profiler_project_vector(rich_db):
    emb = HashingEmbedder()
    qvec = emb.embed(["completely unrelated opera singer biography"])[0]
    insert_simple_conversation(rich_db, "opera", "Opera", None, [("user", "completely unrelated opera singer biography")])
    base = RetrievalContext(rich_db, emb).features("opera", R_GDN)["semantic_alignment"]
    _store_vector(rich_db, "project", R_GDN, qvec, emb.model_id, "profile-v1")
    boosted = RetrievalContext(rich_db, emb).features("opera", R_GDN)["semantic_alignment"]
    assert boosted > base
    assert boosted == pytest.approx(1.0)


def _drop_aux_cache(db):
    with db.tx() as c:
        c.execute("DELETE FROM embeddings WHERE owner_type IN ('intent', 'project_text')")


def test_aux_vectors_are_cached_between_runs(rich_db):
    first = CountingEmbedder()
    RetrievalContext(rich_db, first)
    again = CountingEmbedder()
    RetrievalContext(rich_db, again)
    assert len(again.texts) < len(first.texts)
    assert rich_db.scalar("SELECT COUNT(*) FROM embeddings WHERE owner_type = 'intent'") > 0


def test_uses_stored_conversation_vectors_when_hash_matches(rich_db):
    plain = CountingEmbedder()
    RetrievalContext(rich_db, plain)
    _drop_aux_cache(rich_db)
    stored = CountingEmbedder()
    ref = HashingEmbedder()
    for r in rich_db.query("SELECT id, content_hash FROM conversations"):
        _store_vector(rich_db, "conversation", r["id"], ref.embed([r["id"]])[0], stored.model_id, r["content_hash"])
    RetrievalContext(rich_db, stored)
    _drop_aux_cache(rich_db)
    n_conv = rich_db.scalar("SELECT COUNT(*) FROM conversations WHERE current_project_id IS NOT NULL")
    assert len(plain.texts) - len(stored.texts) == n_conv  # no conversation re-embedded
    # a stale hash means the stored vector is ignored
    with rich_db.tx() as c:
        c.execute("UPDATE embeddings SET content_hash = 'old' WHERE owner_type = 'conversation'")
    stale = CountingEmbedder()
    RetrievalContext(rich_db, stale)
    assert len(stale.texts) == len(plain.texts)


def test_profile_and_aliases_feed_lexical_and_examples(db):
    upsert_project(db, "g-p-a", None)
    upsert_project(db, "g-p-b", None)
    insert_simple_conversation(db, "a1", "Something", "g-p-a", [("user", "generic talk about things")])
    insert_simple_conversation(db, "a2", "Something else", "g-p-a", [("user", "more generic talk")])
    insert_simple_conversation(db, "b1", "Other", "g-p-b", [("user", "other generic talk")])
    prof = ProjectProfile(project_id="g-p-a", current_name="Project a", primary_topics=["kayak", "paddle"],
                          unique_entities=["Hobie"], representative_conversation_ids=["a2"])
    with db.tx() as c:
        c.execute("UPDATE projects SET semantic_profile = ?, profile_version = 2 WHERE id = 'g-p-a'",
                  (prof.model_dump_json(),))
        c.execute("INSERT INTO project_aliases VALUES ('g-p-b', 'Chess club', 'user', ?)", (utcnow(),))
    insert_simple_conversation(db, "q1", "Kayak", None, [("user", "which kayak paddle for a Hobie?")])
    insert_simple_conversation(db, "q2", "Chess club", None, [("user", "chess club opening night")])
    ctx = RetrievalContext(db, HashingEmbedder())
    assert ctx.features("q1", "g-p-a")["unique_entities"] > ctx.features("q1", "g-p-b")["unique_entities"]
    assert ctx.features("q2", "g-p-b")["title_similarity"] > ctx.features("q2", "g-p-a")["title_similarity"]
    assert ctx.examples("g-p-a", exclude="a1")[0] == "a2"
    assert "a1" not in ctx.examples("g-p-a", exclude="a1")


def test_hebrew_prefix_normalisation_in_lexical_index():
    docs = {"home": term_counts(["משכנתא לדירה ראשונה"]), "car": term_counts(["החלפת שמן במנוע"])}
    idx = LexicalIndex(docs)
    q = term_counts(["והמשכנתא שלי"])
    assert idx.score(q, "home") > 0.0
    assert idx.score(q, "car") == 0.0
    assert idx.score(Counter(), "home") == 0.0
    assert idx.score(q, "missing") == 0.0


def test_lexical_unknown_terms_dilute_score_and_leave_one_out():
    docs = {"p": term_counts(["printer nozzle filament"]), "q": term_counts(["garden soil"])}
    idx = LexicalIndex(docs)
    known = idx.score(term_counts(["nozzle filament"]), "p")
    diluted = idx.score(term_counts(["nozzle filament festival volunteer registration"]), "p")
    assert 0.0 < diluted < known <= 1.0
    minus = term_counts(["printer nozzle filament"])
    assert idx.score(term_counts(["nozzle"]), "p", minus=minus) == 0.0


def test_title_and_entity_helpers():
    assert dice(trigram_set("Filament jam"), trigram_set("filament jam")) == pytest.approx(1.0)
    assert dice(set(), {"abc"}) == 0.0
    assert entity_overlap(["Bambu P1S", "PLA"], ["pla", "PETG"]) == pytest.approx(0.5)
    assert entity_overlap([], ["x"]) is None


def test_hebrew_and_mixed_conversations_get_candidates(seeded_db):
    ctx = RetrievalContext(seeded_db, HashingEmbedder())
    for cid in ("c-fin-2", "c-hom-1", "c-un-5"):
        cands = ctx.candidates(cid)
        assert any(c.project_id != NO_MATCH for c in cands)
    assert HOME in {c.project_id for c in ctx.candidates("c-hom-1")}


def test_rich_projects_cover_all(rich_db):
    ctx = RetrievalContext(rich_db, HashingEmbedder())
    assert set(ctx.projects) == {R_FIN, R_PRN, R_GDN, R_CAR}
    assert all(len(info.members) == 4 for info in ctx.projects.values())
    assert set(ctx.anchors) == set(HEURISTIC_FEATURES)
    assert dumps(ctx.anchors)  # serialisable for debugging
