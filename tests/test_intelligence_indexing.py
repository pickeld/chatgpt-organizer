"""indexing/: normalisation, language detection, chunking and the vector store."""

from __future__ import annotations

import json

import numpy as np
import pytest
from organizer.indexing import cache
from organizer.indexing.chunker import TARGET_CHARS, build_chunks, pack_messages
from organizer.indexing.normalize import (
    Msg,
    active_messages,
    clean_text,
    clip_words,
    compact_code_blocks,
    conversation_text,
    detect_language,
    safe_clip,
)
from organizer.indexing.vector_store import (
    VectorStore,
    document_hash,
    embed_conversations,
    ensure_conversation_vectors,
)
from organizer.llm.embeddings import HashingEmbedder
from organizer.storage.db import dumps
from organizer.storage.repo import insert_simple_conversation


@pytest.fixture
def emb() -> HashingEmbedder:
    return HashingEmbedder()


# --------------------------------------------------------------------------- language


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("How does my RSU vesting schedule work?", "en"),
        ("איך מחשבים מס רווח הון על מכירת מניות RSU בישראל?", "he"),  # Latin acronym inside Hebrew
        ("המדפסת מדפיסה PLA על משטח PEI", "he"),
        ("תעזור לי עם ה-budget החודשי, הוצאות on groceries ו-savings", "mixed"),
        ("12345 !!! ...", "unknown"),
        ("", "unknown"),
        ("ok", "unknown"),
    ],
)
def test_detect_language(text, expected):
    assert detect_language(text) == expected


def test_detect_language_on_seeded_conversations(seeded_db):
    langs = {cid: detect_language(conversation_text(seeded_db, cid)) for cid in ("c-fin-1", "c-fin-2", "c-un-5")}
    assert langs == {"c-fin-1": "en", "c-fin-2": "he", "c-un-5": "mixed"}


# --------------------------------------------------------------------------- cleaning


def test_clean_text_strips_invisible_and_citations():
    raw = ("Hello\u200f world\u00a0\ue200cite\ue202turn0search1\ue201 \u30104:0\u2020source\u3011 "
           "![img](http://x/y.png)\r\n\r\n\r\nnext")
    out = clean_text(raw)
    assert "\u200f" not in out and "\ue200" not in out and "source" not in out and "img" not in out
    assert out.startswith("Hello world") and out.endswith("next")
    assert "\n\n\n" not in out
    assert clean_text(None) == ""
    assert "\n" not in clean_text("a\n\nb", keep_newlines=False)


def test_clean_text_replaces_blobs():
    assert "[blob]" in clean_text("data:" + "A" * 300)


def test_compact_code_blocks():
    code = "```python\n" + "\n".join(f"line{i}" for i in range(40)) + "\n```"
    out = compact_code_blocks(code, max_lines=5)
    assert "line4" in out and "line5" not in out and "35 more lines" in out
    short = "```\nx = 1\n```"
    assert compact_code_blocks(short) == short


def test_clip_helpers():
    assert clip_words("alpha beta gamma delta epsilon", 20) == "alpha beta gamma…"
    assert clip_words("short", 10) == "short"
    assert safe_clip("x" * 100, 10) == "x" * 10
    assert len(safe_clip("y" * 1000, 200)) <= 200


# --------------------------------------------------------------------------- conversation text


def _add_message(db, conv_id, mid, role, text, position, *, content_type="text", active=1):
    with db.tx() as c:
        c.execute(
            "INSERT INTO messages (id, conversation_id, role, content_type, text, position, on_active_branch, weight) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (mid, conv_id, role, content_type, text, position, active, 1.0),
        )


def test_conversation_text_user_first_and_skips_noise(seeded_db):
    db = seeded_db
    _add_message(db, "c-fin-1", "tool-1", "tool", "TOOL OUTPUT NOISE", 5)
    _add_message(db, "c-fin-1", "exec-1", "assistant", "EXEC NOISE", 6, content_type="execution_output")
    _add_message(db, "c-fin-1", "off-1", "user", "OFF BRANCH TEXT", None, active=0)
    _add_message(db, "c-fin-1", "u-late", "user", "And what about the 83(b) election?", 7)
    text = conversation_text(db, "c-fin-1")
    assert text.startswith("RSU vesting")
    assert "NOISE" not in text and "OFF BRANCH" not in text
    # all user text comes before the assistant's, even the late user message
    assert text.index("83(b)") < text.index("RSUs vest on a schedule")
    chrono = conversation_text(db, "c-fin-1", user_first=False)
    assert chrono.index("RSUs vest on a schedule") < chrono.index("83(b)")
    assert "User: How does my RSU" in chrono


def test_conversation_text_clips_with_user_priority(db):
    turns = [("user", "user words " * 400), ("assistant", "assistant words " * 400)]
    insert_simple_conversation(db, "c-long", "Long", None, turns)
    text = conversation_text(db, "c-long", max_chars=2000)
    assert len(text) <= 2000
    assert text.count("user words") > text.count("assistant words")
    assert "[truncated]" in text


def test_active_messages_order(seeded_db):
    msgs = active_messages(seeded_db, "c-hom-1")
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert msgs[0].id == "c-hom-1-m0"


# --------------------------------------------------------------------------- chunking


def _long_turns(n: int) -> list[tuple[str, str]]:
    return [("user" if i % 2 == 0 else "assistant", f"Message {i} about filament jams. " * 25) for i in range(n)]


def test_build_chunks_respects_message_boundaries(db):
    insert_simple_conversation(db, "c-chunk", "Chunky", None, _long_turns(8))
    n = build_chunks(db, "c-chunk")
    rows = db.query("SELECT * FROM chunks WHERE conversation_id = 'c-chunk' ORDER BY seq")
    assert n == len(rows) >= 3
    seen: list[str] = []
    for r in rows:
        ids = json.loads(r["message_ids"])
        assert ids and len(r["text"]) <= TARGET_CHARS * 1.25
        seen += ids
        assert r["id"] == f"c-chunk:{r['seq']}"
        assert 1.0 <= r["weight"] <= 2.0
    assert seen == [f"c-chunk-m{i}" for i in range(8)]  # every message once, in order


def test_build_chunks_splits_oversized_message(db):
    insert_simple_conversation(db, "c-huge", "Huge", None, [("user", "A sentence about Orion. " * 300)])
    n = build_chunks(db, "c-huge")
    rows = db.query("SELECT message_ids, weight FROM chunks WHERE conversation_id = 'c-huge'")
    assert n == len(rows) > 2
    assert all(r["message_ids"] == '["c-huge-m0"]' and r["weight"] == 2.0 for r in rows)


def test_build_chunks_idempotent_and_writes_no_vectors(db, emb):
    insert_simple_conversation(db, "c-chunk", "Chunky", None, _long_turns(6))
    build_chunks(db, "c-chunk")
    before = {r["id"]: r["content_hash"] for r in db.query("SELECT id, content_hash FROM chunks")}
    embed_conversations(db, emb)
    gen = cache.generation(db, "conversation")
    assert build_chunks(db, "c-chunk") == len(before)
    assert {r["id"]: r["content_hash"] for r in db.query("SELECT id, content_hash FROM chunks")} == before
    # change content: fewer chunks; the conversation vector is not touched by the chunker
    insert_simple_conversation(db, "c-chunk", "Chunky", None, _long_turns(2))
    n = build_chunks(db, "c-chunk")
    assert n < len(before)
    assert cache.generation(db, "conversation") == gen
    assert db.scalar("SELECT COUNT(*) FROM embeddings WHERE owner_type = 'chunk'") == 0


def test_pack_messages_weights():
    msgs = [Msg("a", "user", "hi there", 0, 2.0), Msg("b", "assistant", "hello", 1, 1.0)]
    chunks = pack_messages(msgs)
    assert len(chunks) == 1 and chunks[0].message_ids == ["a", "b"] and chunks[0].weight == 1.5
    assert pack_messages([]) == []


# --------------------------------------------------------------------------- vector store


def test_vector_store_roundtrip_and_search(db):
    vs = VectorStore(db)
    vs.upsert("project", "a", np.array([3.0, 4.0, 0.0]), model="m", content_hash="h1")
    vs.upsert("project", "b", np.array([0.0, 1.0, 0.0]), model="m", content_hash="h2")
    vs.upsert("project", "c", np.array([0.0, 0.0, 2.0]), model="m", content_hash="h3")
    got = vs.get_many("project", ["a", "zzz"], model="m")
    assert set(got) == {"a"} and np.isclose(np.linalg.norm(got["a"]), 1.0)
    assert got["a"].dtype == np.float32
    res = vs.search("project", np.array([0.0, 1.0, 0.1]), model="m", k=2)
    assert [r[0] for r in res] == ["b", "a"] and res[0][1] > res[1][1]
    assert vs.search("project", np.array([0.0, 1.0, 0.0]), model="m", k=5, ids=["c"])[0][0] == "c"
    assert vs.search("project", np.array([0.0, 1.0, 0.0]), model="m", k=5, ids=["nope"]) == []
    assert vs.search("project", np.array([0.0, 1.0, 0.0]), model="other", k=5) == []
    assert vs.hashes("project", model="m") == {"a": "h1", "b": "h2", "c": "h3"}
    with pytest.raises(ValueError):
        vs.search("project", np.array([1.0, 0.0]), model="m", k=1)


def test_vector_store_cache_invalidated_on_upsert(db):
    vs = VectorStore(db)
    other = VectorStore(db)  # a second instance must see writes made through the first
    vs.upsert("project", "a", np.array([1.0, 0.0]), model="m", content_hash="h")
    assert other.search("project", np.array([0.0, 1.0]), model="m", k=1)[0][0] == "a"
    vs.upsert("project", "b", np.array([0.0, 1.0]), model="m", content_hash="h")
    assert other.search("project", np.array([0.0, 1.0]), model="m", k=1)[0][0] == "b"
    vs.upsert("project", "a", np.array([0.0, 1.0]), model="m", content_hash="h2")  # update in place
    assert other.search("project", np.array([0.0, 1.0]), model="m", k=2)[0][1] == pytest.approx(1.0)
    vs.delete("project", ["a", "b"])
    assert other.search("project", np.array([0.0, 1.0]), model="m", k=1) == []


def test_vector_blob_format(db):
    vs = VectorStore(db)
    vs.upsert("conversation", "x", np.array([1.0, 1.0]), model="m", content_hash="h")
    row = db.one("SELECT dim, vector FROM embeddings")
    assert row["dim"] == 2 and len(row["vector"]) == 8
    assert np.allclose(np.frombuffer(row["vector"], dtype="<f4"), [2 ** -0.5, 2 ** -0.5])


# --------------------------------------------------------------------------- embedding conversations


def test_embed_conversations_and_same_topic_search(seeded_db, emb):
    db = seeded_db
    progress: list[float] = []
    n = embed_conversations(db, emb, progress=lambda f, m: progress.append(f))
    assert n == 14
    assert progress[0] == 0.0 and progress[-1] == 1.0 and progress == sorted(progress)
    assert db.scalar("SELECT COUNT(*) FROM embeddings WHERE owner_type = 'conversation'") == 14
    assert db.scalar("SELECT COUNT(*) FROM embeddings WHERE owner_type = 'chunk'") == 0
    assert db.scalar("SELECT COUNT(*) FROM chunks") == 0
    vs = VectorStore(db)
    q = emb.embed(["Bambu printer filament jam in the extruder nozzle"], kind="query")[0]
    top = [cid for cid, _ in vs.search("conversation", q, model=emb.model_id, k=2)]
    assert set(top) <= {"c-3d-1", "c-un-2"} and top[0] == "c-3d-1"
    q2 = emb.embed(["RSU stock grant vesting taxes"], kind="query")[0]
    top2 = [cid for cid, _ in vs.search("conversation", q2, model=emb.model_id, k=2)]
    assert set(top2) == {"c-fin-1", "c-un-1"}
    # restricted search
    only = vs.search("conversation", q2, model=emb.model_id, k=3, ids=["c-fin-3", "c-3d-1"])
    assert {cid for cid, _ in only} == {"c-fin-3", "c-3d-1"}


def test_embed_conversations_only_changed(seeded_db, emb):
    db = seeded_db
    assert embed_conversations(db, emb) == 14
    assert embed_conversations(db, emb) == 0
    # content change -> that conversation only
    insert_simple_conversation(db, "c-fin-3", "Budget spreadsheet", "g-p-fin00000000000000000000000000001",
                               [("user", "Monthly budget with a new savings goal")])
    assert embed_conversations(db, emb) == 1
    # analysis change also changes the document
    row = db.one("SELECT content_hash FROM conversations WHERE id = 'c-fin-1'")
    with db.tx() as c:
        c.execute("UPDATE conversations SET summary = 'RSU taxes', primary_intent = 'understand RSU tax', "
                  "topics = ?, analyzed_hash = ? WHERE id = 'c-fin-1'", (dumps(["RSU"]), row["content_hash"]))
    assert embed_conversations(db, emb) == 1
    assert embed_conversations(db, emb, only_changed=False) == 14


def test_embed_conversations_removes_orphans(seeded_db, emb):
    db = seeded_db
    embed_conversations(db, emb)
    with db.tx() as c:
        c.execute("DELETE FROM conversations WHERE id = 'c-un-3'")
    embed_conversations(db, emb)
    owners = {r[0] for r in db.query("SELECT owner_id FROM embeddings")}
    assert "c-un-3" not in owners and not any(o.startswith("c-un-3:") for o in owners)


def test_document_hash_tracks_analysis(seeded_db):
    row = dict(seeded_db.one("SELECT id, title, content_hash, analyzed_hash, summary, primary_intent, topics "
                             "FROM conversations WHERE id = 'c-fin-1'"))
    h0 = document_hash(row)
    row.update(summary="x", primary_intent="y", topics='["z"]')
    assert document_hash(row) == h0  # analysis not current -> ignored
    row["analyzed_hash"] = row["content_hash"]
    assert document_hash(row) != h0


def test_ensure_conversation_vectors_embeds_only_missing(seeded_db, emb):
    vecs = ensure_conversation_vectors(seeded_db, emb, ["c-fin-1", "c-fin-2", "missing"])
    assert set(vecs) == {"c-fin-1", "c-fin-2"}
    assert seeded_db.scalar("SELECT COUNT(*) FROM embeddings") == 2
    assert seeded_db.scalar("SELECT COUNT(*) FROM chunks") == 0


class _SpyEmbedder(HashingEmbedder):
    def __init__(self) -> None:
        super().__init__()
        self.inputs: list[str] = []

    def embed(self, texts, kind="passage"):
        self.inputs += list(texts)
        return super().embed(texts, kind)


def test_embedding_inputs_are_documents_only(seeded_db):
    """New, changed and scoped runs embed one document per conversation and never a chunk."""
    db = seeded_db
    insert_simple_conversation(db, "c-long", "Long", None, _long_turns(8))  # several chunks' worth of text
    spy = _SpyEmbedder()
    assert embed_conversations(db, spy) == 15
    assert len(spy.inputs) == 15
    spy.inputs.clear()
    insert_simple_conversation(db, "c-long", "Long", None, _long_turns(10))
    assert embed_conversations(db, spy) == 1 and len(spy.inputs) == 1
    spy.inputs.clear()
    assert embed_conversations(db, spy, only_changed=False, conversation_ids=["c-long", "c-fin-1"]) == 2
    assert len(spy.inputs) == 2
    assert db.scalar("SELECT COUNT(*) FROM embeddings WHERE owner_type = 'chunk'") == 0
    assert db.scalar("SELECT COUNT(*) FROM chunks") == 0


def test_migration_0005_drops_only_chunk_data(tmp_path, emb):
    """A pre-0005 database with chunk rows and mixed vector types: only chunk data disappears."""
    from organizer.storage.db import Database

    d = Database(tmp_path / "old.sqlite")
    d.migrate()
    with d.tx() as c:
        c.execute("DELETE FROM schema_migrations WHERE version = '0005_drop_unused_chunk_data'")
    insert_simple_conversation(d, "c-a", "A", None, _long_turns(6))
    insert_simple_conversation(d, "c-b", "B", None, [("user", "short")])
    build_chunks(d, "c-a")
    vs = VectorStore(d)
    vs.upsert("conversation", "c-a", np.array([1.0, 0.0]), model="m1", content_hash="h")
    vs.upsert("conversation", "c-b", np.array([0.0, 1.0]), model="m2", content_hash="h")
    vs.upsert("project", "p", np.array([1.0, 1.0]), model="m1", content_hash="h")
    for model in ("m1", "m2"):
        vs.upsert("chunk", "c-a:0", np.array([1.0, 0.0]), model=model, content_hash="h")
        vs.upsert("chunk", "c-a:1", np.array([0.0, 1.0]), model=model, content_hash="h")
    assert d.scalar("SELECT COUNT(*) FROM chunks") >= 2
    assert d.migrate() == ["0005_drop_unused_chunk_data"]
    assert d.scalar("SELECT COUNT(*) FROM chunks") == 0
    left = sorted(tuple(r) for r in d.query("SELECT owner_type, owner_id, model FROM embeddings"))
    assert left == [("conversation", "c-a", "m1"), ("conversation", "c-b", "m2"), ("project", "p", "m1")]
    assert d.scalar("SELECT COUNT(*) FROM messages WHERE conversation_id = 'c-a'") == 6
    d.close()


def test_chunk_data_written_after_0005_is_purged_by_the_next_full_embed(db, emb):
    """An older image (it still builds chunks and chunk vectors) ran after 0005; this image's migrations are then a
    no-op, so the full-scope embed removes the chunk data again. Scoped runs leave it to the full pass."""
    insert_simple_conversation(db, "c-a", "A", None, _long_turns(6))
    build_chunks(db, "c-a")
    vs = VectorStore(db)
    vs.upsert("chunk", "c-a:0", np.array([1.0, 0.0]), model="old-model", content_hash="h")
    vs.upsert("project", "p", np.array([1.0, 1.0]), model="old-model", content_hash="h")
    assert db.migrate() == []
    embed_conversations(db, emb, conversation_ids=["c-a"])
    assert db.scalar("SELECT COUNT(*) FROM chunks") > 0
    embed_conversations(db, emb)
    assert db.scalar("SELECT COUNT(*) FROM chunks") == 0
    assert db.scalar("SELECT COUNT(*) FROM embeddings WHERE owner_type = 'chunk'") == 0
    assert db.scalar("SELECT COUNT(*) FROM embeddings WHERE owner_type = 'project'") == 1
    assert db.scalar("SELECT COUNT(*) FROM embeddings WHERE owner_type = 'conversation'") == 1
