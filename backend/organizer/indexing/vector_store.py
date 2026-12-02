"""Local vector index over the `embeddings` table (spec §10: local index first).

Vectors are float32 little-endian blobs, L2-normalised, keyed by (owner_type, owner_id, model). Search is
brute-force cosine similarity with numpy over a matrix cached per (owner_type, model); any write through
this package invalidates the cache. That is plenty for a personal history (tens of thousands of vectors);
Qdrant or pgvector can replace this class behind the same methods when needed.

`embed_conversations` maintains one vector per conversation (title + analysis + user-weighted text) plus
one vector per chunk, recomputing only what changed.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

import numpy as np

from ..llm.base import Embedder, l2_normalise
from ..storage.db import Database, loads, utcnow
from . import cache
from .chunker import build_chunks
from .normalize import active_messages, clean_text, render_text

log = logging.getLogger(__name__)

Progress = Callable[[float, str], None] | None

# Bump when the conversation document format changes: every conversation vector is then recomputed.
DOC_VERSION = "conv-doc-v1"
DOC_MAX_CHARS = 6000
DEFAULT_BATCH = 32


def _to_blob(vec: np.ndarray) -> tuple[bytes, int]:
    v = l2_normalise(np.asarray(vec, dtype=np.float32).reshape(-1))[0]
    return v.astype("<f4").tobytes(), int(v.shape[0])


def _from_blob(blob: bytes, dim: int) -> np.ndarray:
    v = np.frombuffer(blob, dtype="<f4")
    if v.shape[0] != dim:
        raise ValueError(f"vector blob has {v.shape[0]} values, expected {dim}")
    return v.astype(np.float32)


@dataclass
class _Matrix:
    token: tuple[int, int, str | None]
    ids: list[str]
    index: dict[str, int]
    matrix: np.ndarray  # (n, dim) float32, rows L2-normalised


class VectorStore:
    """Read/write access to stored vectors plus cached brute-force cosine search."""

    def __init__(self, db: Database):
        self.db = db
        self._cache: dict[tuple[str, str], _Matrix] = {}

    # -- writes ------------------------------------------------------------
    def upsert(self, owner_type: str, owner_id: str, vec: np.ndarray, *, model: str, content_hash: str) -> None:
        self.upsert_many(owner_type, [(owner_id, vec, content_hash)], model=model)

    def upsert_many(self, owner_type: str, items: Iterable[tuple[str, np.ndarray, str]], *, model: str) -> int:
        now = utcnow()
        rows = []
        for owner_id, vec, content_hash in items:
            blob, dim = _to_blob(vec)
            rows.append((owner_type, owner_id, model, dim, blob, content_hash, now))
        if not rows:
            return 0
        with self.db.tx() as conn:
            conn.executemany(
                "INSERT INTO embeddings (owner_type, owner_id, model, dim, vector, content_hash, created_at) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(owner_type, owner_id, model) DO UPDATE SET "
                "dim = excluded.dim, vector = excluded.vector, content_hash = excluded.content_hash, "
                "created_at = excluded.created_at",
                rows,
            )
        self.invalidate(owner_type)
        return len(rows)

    def delete(self, owner_type: str, owner_ids: Iterable[str], *, model: str | None = None) -> int:
        ids = list(owner_ids)
        if not ids:
            return 0
        n = 0
        with self.db.tx() as conn:
            for i in range(0, len(ids), 500):
                part = ids[i : i + 500]
                marks = ",".join("?" * len(part))
                sql = f"DELETE FROM embeddings WHERE owner_type = ? AND owner_id IN ({marks})"  # noqa: S608
                params: list[str] = [owner_type, *part]
                if model is not None:
                    sql += " AND model = ?"
                    params.append(model)
                n += conn.execute(sql, params).rowcount
        self.invalidate(owner_type)
        return n

    def invalidate(self, owner_type: str | None = None) -> None:
        """Drop cached matrices (this instance) and tell other instances in this process."""
        for key in [k for k in self._cache if owner_type is None or k[0] == owner_type]:
            del self._cache[key]
        for ot in [owner_type] if owner_type else ["conversation", "chunk", "project"]:
            cache.bump(self.db, ot)

    # -- reads -------------------------------------------------------------
    def get(self, owner_type: str, owner_id: str, *, model: str) -> np.ndarray | None:
        return self.get_many(owner_type, [owner_id], model=model).get(owner_id)

    def get_many(self, owner_type: str, ids: Sequence[str], *, model: str) -> dict[str, np.ndarray]:
        out: dict[str, np.ndarray] = {}
        ids = list(dict.fromkeys(ids))
        for i in range(0, len(ids), 500):
            part = ids[i : i + 500]
            marks = ",".join("?" * len(part))
            for r in self.db.query(
                f"SELECT owner_id, dim, vector FROM embeddings WHERE owner_type = ? AND model = ? "  # noqa: S608
                f"AND owner_id IN ({marks})",
                [owner_type, model, *part],
            ):
                out[r["owner_id"]] = _from_blob(r["vector"], r["dim"])
        return out

    def hashes(self, owner_type: str, *, model: str) -> dict[str, str]:
        """owner_id -> content_hash of the stored vector."""
        return {
            r["owner_id"]: r["content_hash"]
            for r in self.db.query(
                "SELECT owner_id, content_hash FROM embeddings WHERE owner_type = ? AND model = ?",
                (owner_type, model),
            )
        }

    def _token(self, owner_type: str, model: str) -> tuple[int, int, str | None]:
        row = self.db.one(
            "SELECT COUNT(*) AS n, MAX(created_at) AS ts FROM embeddings WHERE owner_type = ? AND model = ?",
            (owner_type, model),
        )
        return cache.generation(self.db, owner_type), int(row["n"]), row["ts"]

    def matrix(self, owner_type: str, *, model: str) -> tuple[list[str], np.ndarray]:
        """All vectors of one owner type and model as (ids, matrix). Cached until the next write."""
        key = (owner_type, model)
        token = self._token(owner_type, model)
        hit = self._cache.get(key)
        if hit is None or hit.token != token:
            rows = self.db.query(
                "SELECT owner_id, dim, vector FROM embeddings WHERE owner_type = ? AND model = ? ORDER BY owner_id",
                (owner_type, model),
            )
            dims = {r["dim"] for r in rows}
            if len(dims) > 1:  # should not happen for one model id; keep the most common dimension
                common = max(dims, key=lambda d: sum(1 for r in rows if r["dim"] == d))
                log.warning("embeddings for %s/%s have mixed dimensions %s", owner_type, model, sorted(dims))
                rows = [r for r in rows if r["dim"] == common]
            ids = [r["owner_id"] for r in rows]
            m = (np.stack([_from_blob(r["vector"], r["dim"]) for r in rows]) if rows
                 else np.zeros((0, 0), np.float32))
            hit = _Matrix(token, ids, {i: n for n, i in enumerate(ids)}, m)
            self._cache[key] = hit
        return hit.ids, hit.matrix

    def search(self, owner_type: str, query_vec: np.ndarray, *, model: str, k: int = 10,
               ids: Iterable[str] | None = None) -> list[tuple[str, float]]:
        """Top-k (owner_id, cosine similarity), best first. `ids` restricts the search to those owners."""
        all_ids, m = self.matrix(owner_type, model=model)
        if m.shape[0] == 0 or k <= 0:
            return []
        q = l2_normalise(np.asarray(query_vec, dtype=np.float32).reshape(-1))[0]
        if q.shape[0] != m.shape[1]:
            raise ValueError(f"query has dimension {q.shape[0]}, index {owner_type}/{model} has {m.shape[1]}")
        hit = self._cache[(owner_type, model)]
        if ids is not None:
            rows = sorted({hit.index[i] for i in ids if i in hit.index})
            if not rows:
                return []
            sub = m[rows]
            sub_ids = [all_ids[r] for r in rows]
        else:
            sub, sub_ids = m, all_ids
        scores = sub @ q
        k = min(k, len(sub_ids))
        top = np.argpartition(-scores, k - 1)[:k] if k < len(sub_ids) else np.arange(len(sub_ids))
        top = sorted(top, key=lambda i: (-float(scores[i]), sub_ids[i]))
        return [(sub_ids[i], float(scores[i])) for i in top]


# --------------------------------------------------------------------------- conversation documents


def _analysis_fields(row: dict) -> tuple[str, str, list[str]] | None:
    """(intent, summary, topics) when the stored analysis matches the current content."""
    if not row.get("analyzed_hash") or row["analyzed_hash"] != row["content_hash"]:
        return None
    return (row.get("primary_intent") or "", row.get("summary") or "", list(loads(row.get("topics"), []) or []))


def document_hash(row: dict) -> str:
    """Hash of everything the conversation vector is computed from (content + analysis + format)."""
    payload = [DOC_VERSION, row["content_hash"], _analysis_fields(row)]
    return "sha256:" + hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def conversation_document(db: Database, row: dict, *, max_chars: int = DOC_MAX_CHARS) -> str:
    """Text embedded for one conversation: title, analysis (if current), then user-weighted text."""
    title = clean_text(row.get("title") or "", keep_newlines=False)
    head = [title] if title else []
    fields = _analysis_fields(row)
    if fields:
        intent, summary, topics = fields
        head += [s for s in (intent, summary, ", ".join(topics)) if s]
    head_text = "\n".join(head)
    body = render_text("", active_messages(db, row["id"]), max_chars=max(0, max_chars - len(head_text) - 2))
    return f"{head_text}\n\n{body}".strip()


_CONV_COLS = "id, title, content_hash, analyzed_hash, summary, primary_intent, topics"


def _conversation_rows(db: Database, ids: Sequence[str] | None = None) -> list[dict]:
    if ids is None:
        return [dict(r) for r in db.query(f"SELECT {_CONV_COLS} FROM conversations ORDER BY id")]  # noqa: S608
    out: list[dict] = []
    ids = list(dict.fromkeys(ids))
    for i in range(0, len(ids), 500):
        part = ids[i : i + 500]
        marks = ",".join("?" * len(part))
        out += [dict(r) for r in db.query(
            f"SELECT {_CONV_COLS} FROM conversations WHERE id IN ({marks}) ORDER BY id", part)]  # noqa: S608
    return out


def _embed_in_batches(embedder: Embedder, texts: list[str], batch_size: int,
                      on_batch: Callable[[int], None] | None = None) -> np.ndarray:
    parts: list[np.ndarray] = []
    for i in range(0, len(texts), batch_size):
        batch = [t if t.strip() else " " for t in texts[i : i + batch_size]]
        parts.append(np.asarray(embedder.embed(batch, kind="passage"), dtype=np.float32))
        if on_batch:
            on_batch(min(i + batch_size, len(texts)))
    return np.concatenate(parts) if parts else np.zeros((0, 0), np.float32)


def ensure_conversation_vectors(db: Database, embedder: Embedder, ids: Sequence[str], *,
                                batch_size: int = DEFAULT_BATCH) -> dict[str, np.ndarray]:
    """Vectors for `ids`, embedding (and storing) only those missing or stale. Chunks are not touched."""
    store = VectorStore(db)
    rows = _conversation_rows(db, ids)
    current = store.hashes("conversation", model=embedder.model_id)
    stale = [r for r in rows if current.get(r["id"]) != document_hash(r)]
    if stale:
        vecs = _embed_in_batches(embedder, [conversation_document(db, r) for r in stale], batch_size)
        store.upsert_many("conversation", [(r["id"], vecs[n], document_hash(r)) for n, r in enumerate(stale)],
                          model=embedder.model_id)
    return store.get_many("conversation", [r["id"] for r in rows], model=embedder.model_id)


def embed_conversations(db: Database, embedder: Embedder, *, only_changed: bool = True, progress: Progress = None,
                        batch_size: int = DEFAULT_BATCH, conversation_ids: Sequence[str] | None = None) -> int:
    """Embed conversations (one document vector each) and their chunks. Returns conversations embedded.

    With `only_changed`, a conversation is re-embedded only when its document hash (content hash +
    current analysis + document format) differs from the stored vector's, and a chunk only when its
    content hash differs. Orphaned vectors (deleted conversations / chunks) are removed.
    """
    store = VectorStore(db)
    model = embedder.model_id
    rows = _conversation_rows(db, conversation_ids)
    current = store.hashes("conversation", model=model) if only_changed else {}
    todo = [r for r in rows if not only_changed or current.get(r["id"]) != document_hash(r)]

    def report(frac: float, msg: str) -> None:
        if progress:
            progress(min(1.0, max(0.0, frac)), msg)

    report(0.0, f"embedding {len(todo)} of {len(rows)} conversations")
    for n, r in enumerate(todo):
        build_chunks(db, r["id"])
        if n % 50 == 0:
            report(0.1 * n / max(1, len(todo)), f"chunked {n}/{len(todo)} conversations")

    # Chunk vectors that are missing or stale (any conversation in scope, so interrupted runs heal).
    scope = {r["id"] for r in rows}
    chunk_rows = db.query(
        "SELECT c.id, c.conversation_id, c.text, c.content_hash, e.content_hash AS vec_hash FROM chunks c "
        "LEFT JOIN embeddings e ON e.owner_type = 'chunk' AND e.owner_id = c.id AND e.model = ? "
        "ORDER BY c.conversation_id, c.seq",
        (model,),
    )
    todo_ids = {r["id"] for r in todo}
    chunk_todo = [
        c for c in chunk_rows
        if c["conversation_id"] in scope
        and (c["vec_hash"] != c["content_hash"] or (not only_changed and c["conversation_id"] in todo_ids))
    ]

    total = max(1, len(todo) + len(chunk_todo))
    if todo:
        docs = [conversation_document(db, r) for r in todo]
        vecs = _embed_in_batches(embedder, docs, batch_size,
                                 lambda done: report(0.1 + 0.9 * done / total, f"embedded {done} conversations"))
        store.upsert_many("conversation", [(r["id"], vecs[n], document_hash(r)) for n, r in enumerate(todo)],
                          model=model)
    if chunk_todo:
        vecs = _embed_in_batches(
            embedder, [c["text"] for c in chunk_todo], batch_size,
            lambda done: report(0.1 + 0.9 * (len(todo) + done) / total, f"embedded {done} chunks"))
        store.upsert_many("chunk", [(c["id"], vecs[n], c["content_hash"]) for n, c in enumerate(chunk_todo)],
                          model=model)

    if conversation_ids is None:
        _remove_orphans(db, store)
    report(1.0, f"embedded {len(todo)} conversations, {len(chunk_todo)} chunks")
    return len(todo)


def _remove_orphans(db: Database, store: VectorStore) -> None:
    conv = [r[0] for r in db.query(
        "SELECT e.owner_id FROM embeddings e LEFT JOIN conversations c ON c.id = e.owner_id "
        "WHERE e.owner_type = 'conversation' AND c.id IS NULL")]
    chunk = [r[0] for r in db.query(
        "SELECT e.owner_id FROM embeddings e LEFT JOIN chunks c ON c.id = e.owner_id "
        "WHERE e.owner_type = 'chunk' AND c.id IS NULL")]
    if conv:
        store.delete("conversation", conv)
    if chunk:
        store.delete("chunk", chunk)
