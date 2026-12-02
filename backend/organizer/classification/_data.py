"""Private read helpers over the shared schema, used by classification and evaluation.

The indexing / intelligence parts own text normalisation, the vector store and project profiles. These helpers
read the same tables directly (vectors: ``embeddings`` rows, float32 little endian, L2-normalised; profiles:
``projects.semantic_profile``), so classification works whether or not those stages have run, and prefers their
output when it exists. Nothing here writes.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field

import numpy as np

from ..llm.redaction import redact_secrets
from ..models import ConversationAnalysis, ProjectProfile
from ..storage.db import Database, loads

log = logging.getLogger(__name__)

_IN_CHUNK = 500
GENERIC_TITLES = {"", "new chat", "untitled", "שיחה חדשה", "צ'אט חדש"}


@dataclass(frozen=True)
class MessageView:
    id: str
    role: str
    text: str
    position: int | None


@dataclass
class ConversationView:
    """One conversation row plus its (possibly missing) analysis."""

    id: str
    title: str
    current_project_id: str | None
    membership_known: bool
    content_hash: str
    language: str
    missing_in_source: bool
    analysis: ConversationAnalysis | None
    metadata: dict[str, object] = field(default_factory=dict)

    @property
    def has_generic_title(self) -> bool:
        return self.title.strip().lower() in GENERIC_TITLES


def chunked(ids: list[str], n: int = _IN_CHUNK) -> Iterable[list[str]]:
    for i in range(0, len(ids), n):
        yield ids[i : i + n]


def active_messages(db: Database, conv_id: str) -> list[MessageView]:
    """Messages on the active branch, in order. Credentials are masked at the source, before any caller clips
    the text (`embedding_text`, `intent_text`, prompt transcripts), see `llm.redaction.redact_secrets`."""
    rows = db.query(
        "SELECT id, role, text, position FROM messages WHERE conversation_id = ? AND on_active_branch = 1 "
        "ORDER BY CASE WHEN position IS NULL THEN 1 ELSE 0 END, position, created_at, id",
        (conv_id,),
    )
    return [MessageView(r["id"], r["role"], redact_secrets(r["text"] or ""), r["position"]) for r in rows]


def message_ids(db: Database, conv_id: str) -> set[str]:
    """Every message id of the conversation (any branch): the only ids evidence may cite."""
    return {r[0] for r in db.query("SELECT id FROM messages WHERE conversation_id = ?", (conv_id,))}


def _analysis_from_row(r: sqlite3.Row) -> ConversationAnalysis | None:
    intent, summary = r["primary_intent"], r["summary"]
    if not (intent or summary):
        return None
    analyzed_hash = r["analyzed_hash"]
    if analyzed_hash is not None and analyzed_hash != r["content_hash"]:
        return None  # analysis of an older version of the conversation: stale, do not use
    try:
        return ConversationAnalysis(
            primary_intent=intent or "",
            summary=summary or "",
            secondary_topics=[str(t) for t in loads(r["topics"], []) or []],
            entities=[str(t) for t in loads(r["entities"], []) or []],
            language=r["language"] or "unknown",
        )
    except (ValueError, TypeError):
        return None


def load_conversation(db: Database, conv_id: str) -> ConversationView | None:
    r = db.one("SELECT * FROM conversations WHERE id = ?", (conv_id,))
    if r is None:
        return None
    try:
        meta = loads(r["metadata"], {}) if r["metadata"] else {}
    except ValueError:
        meta = {}
    return ConversationView(
        id=r["id"],
        title=r["title"] or "",
        current_project_id=r["current_project_id"],
        membership_known=bool(r["membership_known"]),
        content_hash=r["content_hash"],
        language=r["language"] or "unknown",
        missing_in_source=bool(r["missing_in_source"]),
        analysis=_analysis_from_row(r),
        metadata=meta if isinstance(meta, dict) else {},
    )


def embedding_text(conv: ConversationView, messages: list[MessageView], *, max_chars: int = 6000) -> str:
    """User-weighted text for embedding: title, then user messages (75% of the budget), then the assistant."""
    user = "\n".join(m.text for m in messages if m.role == "user" and m.text.strip())
    other = "\n".join(m.text for m in messages if m.role == "assistant" and m.text.strip())
    budget = max(0, max_chars - len(conv.title) - 2)
    user_part = user[: int(budget * 0.75)] if other else user[:budget]
    other_part = other[: max(0, budget - len(user_part))]
    return "\n".join(p for p in (conv.title, user_part, other_part) if p)


def intent_text(conv: ConversationView, messages: list[MessageView], *, max_chars: int = 800) -> str:
    """What the user wanted: the analysis when available, else the title and the first user messages."""
    a = conv.analysis
    if a is not None:
        parts = [a.primary_intent, a.summary, ", ".join(a.secondary_topics), ", ".join(a.entities)]
        return "\n".join(p for p in parts if p)[:max_chars]
    firsts = [m.text for m in messages if m.role == "user" and m.text.strip()][:2]
    title = "" if conv.has_generic_title else conv.title
    return "\n".join(p for p in [title, *firsts] if p)[:max_chars]


def decode_vector(blob: bytes, dim: int) -> np.ndarray:
    return np.frombuffer(blob, dtype="<f4", count=dim).astype(np.float32)


def read_vectors(
    db: Database, owner_type: str, model: str, ids: list[str] | None = None
) -> dict[str, tuple[np.ndarray, str]]:
    """owner_id -> (vector, content_hash) for one owner type and embedding model."""
    out: dict[str, tuple[np.ndarray, str]] = {}
    sql = "SELECT owner_id, dim, vector, content_hash FROM embeddings WHERE owner_type = ? AND model = ?"
    batches: Iterable[list[str] | None] = [None] if ids is None else chunked(ids)
    for batch in batches:
        if batch is None:
            rows = db.query(sql, (owner_type, model))
        else:
            if not batch:
                continue
            rows = db.query(sql + f" AND owner_id IN ({','.join('?' * len(batch))})", (owner_type, model, *batch))
        for r in rows:
            try:
                out[r["owner_id"]] = (decode_vector(r["vector"], int(r["dim"])), r["content_hash"])
            except ValueError:
                log.warning("skipping malformed %s vector %s", owner_type, r["owner_id"])
    return out


def load_profile(raw: str | None) -> ProjectProfile | None:
    if not raw:
        return None
    try:
        return ProjectProfile.model_validate_json(raw)
    except ValueError:
        log.warning("ignoring malformed project profile JSON")
        return None


def project_aliases(db: Database) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for r in db.query("SELECT project_id, alias FROM project_aliases ORDER BY created_at, alias"):
        out.setdefault(r["project_id"], []).append(r["alias"])
    return out


def cached_embed(db: Database, embedder, owner_type: str, items: list[tuple[str, str]]) -> dict[str, np.ndarray]:
    """Embed (id, text) pairs, reusing vectors stored under `owner_type` whose text hash still matches.

    Retrieval needs auxiliary vectors (conversation intents, project profile texts) on every run; caching them in
    the embeddings table keeps a re-run from re-embedding the whole corpus.
    """
    import hashlib

    from ..storage.db import utcnow

    model = embedder.model_id
    hashes = {i: "sha256:" + hashlib.sha256(t.encode("utf-8")).hexdigest() for i, t in items}
    stored = read_vectors(db, owner_type, model, [i for i, _ in items])
    out: dict[str, np.ndarray] = {}
    todo: list[tuple[str, str]] = []
    for i, t in items:
        hit = stored.get(i)
        if hit is not None and hit[1] == hashes[i] and (not embedder.dim or hit[0].shape[0] == embedder.dim):
            out[i] = hit[0]
        else:
            todo.append((i, t))
    if todo:
        vecs = embedder.embed([t for _, t in todo], "passage")
        now = utcnow()
        with db.tx() as c:
            for (i, _t), v in zip(todo, vecs, strict=True):
                v = np.asarray(v, dtype=np.float32)
                out[i] = v
                c.execute(
                    "INSERT INTO embeddings (owner_type, owner_id, model, dim, vector, content_hash, created_at) "
                    "VALUES (?,?,?,?,?,?,?) ON CONFLICT(owner_type, owner_id, model) DO UPDATE SET dim = excluded.dim, "
                    "vector = excluded.vector, content_hash = excluded.content_hash, created_at = excluded.created_at",
                    (owner_type, i, model, int(v.shape[0]), v.astype("<f4").tobytes(), hashes[i], now),
                )
    return out
