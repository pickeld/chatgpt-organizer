"""Chunk long conversations along message boundaries (spec §6 step 1).

A chunk is ~1500 characters of consecutive active-branch messages and remembers which message ids it
came from, so summaries and evidence can point back to source messages. A single message longer than the
target is split into several chunks that all carry its id. `build_chunks` is idempotent: when the chunk
contents (content hashes) are unchanged nothing is written.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from ..discovery.hashing import ROLE_WEIGHTS
from ..llm.redaction import redact_secrets
from ..storage.db import Database, dumps
from . import cache
from .normalize import Msg, active_messages, compact_code_blocks, sentences

TARGET_CHARS = 1500
# A single message is split only when it exceeds the target by more than this share.
_SLACK = 0.25


@dataclass
class Chunk:
    seq: int
    text: str
    message_ids: list[str] = field(default_factory=list)
    weight: float = 1.0

    @property
    def content_hash(self) -> str:
        h = hashlib.sha256(json.dumps([self.text, self.message_ids], ensure_ascii=False).encode())
        return "sha256:" + h.hexdigest()


def _render(m: Msg) -> str:
    return f"{m.role}: {compact_code_blocks(m.text)}"


def _split_long(text: str, target: int) -> list[str]:
    """Split one oversized message into pieces <= target, preferring sentence boundaries.

    Credentials are masked on the whole message first: the embedder redacts each piece separately, and a key
    split across pieces would no longer be recognised (messages from `active_messages` are already masked)."""
    text = redact_secrets(text)
    pieces: list[str] = []
    cur = ""
    for sent in sentences(text) or [text]:
        while len(sent) > target:  # a "sentence" with no punctuation at all
            cut = sent.rfind(" ", 0, target)
            cut = cut if cut > target // 2 else target
            if cur:
                pieces.append(cur)
                cur = ""
            pieces.append(sent[:cut].strip())
            sent = sent[cut:].strip()
        if cur and len(cur) + 1 + len(sent) > target:
            pieces.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    if cur:
        pieces.append(cur)
    return [p for p in pieces if p]


def _weight(roles: list[str]) -> float:
    return round(sum(ROLE_WEIGHTS.get(r, 1.0) for r in roles) / len(roles), 4) if roles else 1.0


def pack_messages(messages: list[Msg], target_chars: int = TARGET_CHARS) -> list[Chunk]:
    """Greedy packing of rendered messages into chunks of about `target_chars` characters."""
    chunks: list[Chunk] = []
    buf: list[str] = []
    ids: list[str] = []
    roles: list[str] = []
    size = 0

    def flush() -> None:
        nonlocal buf, ids, roles, size
        if buf:
            chunks.append(Chunk(len(chunks), "\n\n".join(buf), ids, _weight(roles)))
        buf, ids, roles, size = [], [], [], 0

    for m in messages:
        text = _render(m)
        if len(text) > target_chars * (1 + _SLACK):
            flush()
            for piece in _split_long(text, target_chars):
                chunks.append(Chunk(len(chunks), piece, [m.id], _weight([m.role])))
            continue
        if buf and size + len(text) > target_chars:
            flush()
        buf.append(text)
        ids.append(m.id)
        roles.append(m.role)
        size += len(text) + 2
    flush()
    return chunks


def compute_chunks(db: Database, conv_id: str, *, target_chars: int = TARGET_CHARS) -> list[Chunk]:
    """Chunks for the conversation's active branch (not stored)."""
    return pack_messages(active_messages(db, conv_id), target_chars)


def build_chunks(db: Database, conv_id: str) -> int:
    """(Re)build the stored chunks of one conversation. Returns the number of chunks it now has.

    Unchanged chunks are not rewritten. Embeddings of chunks that disappear or change are deleted, so the
    embedding stage recomputes exactly what is stale.
    """
    wanted = compute_chunks(db, conv_id)
    existing = {
        r["id"]: r["content_hash"]
        for r in db.query("SELECT id, content_hash FROM chunks WHERE conversation_id = ?", (conv_id,))
    }
    wanted_ids = {f"{conv_id}:{c.seq}": c for c in wanted}
    if existing == {cid: c.content_hash for cid, c in wanted_ids.items()}:
        return len(wanted)

    with db.tx() as conn:
        # Vectors of chunks that changed or no longer exist (also those orphaned when the conversation row
        # was replaced and its chunks cascaded away). Chunk ids are '<conv_id>:<seq>', so a range scan works.
        vec_rows = conn.execute(
            "SELECT owner_id, content_hash FROM embeddings WHERE owner_type = 'chunk' AND owner_id > ? "
            "AND owner_id < ?", (f"{conv_id}:", f"{conv_id};")).fetchall()
        stale = sorted({r[0] for r in vec_rows
                        if r[0] not in wanted_ids or wanted_ids[r[0]].content_hash != r[1]})
        for cid in stale:
            conn.execute("DELETE FROM embeddings WHERE owner_type = 'chunk' AND owner_id = ?", (cid,))
        conn.execute("DELETE FROM chunks WHERE conversation_id = ?", (conv_id,))
        conn.executemany(
            "INSERT INTO chunks (id, conversation_id, seq, text, message_ids, weight, content_hash) "
            "VALUES (?,?,?,?,?,?,?)",
            [(cid, conv_id, c.seq, c.text, dumps(c.message_ids), c.weight, c.content_hash)
             for cid, c in wanted_ids.items()],
        )
    if stale:
        cache.bump(db, "chunk")
    return len(wanted)
