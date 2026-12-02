"""Small shared write helpers used by the importer and by tests to seed data."""

from __future__ import annotations

from typing import Any

from ..discovery.hashing import ROLE_WEIGHTS, content_hash
from .db import Database, dumps, utcnow


def upsert_project(db: Database, project_id: str, name: str | None, *, instructions: str | None = None,
                   sharing_status: str = "unknown", source: str = "export") -> None:
    now = utcnow()
    known = 1 if name else 0
    display = name or f"Project {project_id.removeprefix('g-p-')[:8]}"
    with db.tx() as c:
        row = c.execute("SELECT name_known FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            c.execute(
                "INSERT INTO projects (id, original_name, current_name, name_known, instructions, sharing_status, "
                "source, first_seen_at, last_seen_at, last_synced_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (project_id, display, display, known, instructions, sharing_status, source, now, now, now),
            )
        else:
            c.execute("UPDATE projects SET last_seen_at = ?, last_synced_at = ? WHERE id = ?", (now, now, project_id))
            if name and not row["name_known"]:
                c.execute("UPDATE projects SET original_name = ?, current_name = ?, name_known = 1 WHERE id = ?",
                          (name, name, project_id))
            if instructions is not None:
                c.execute("UPDATE projects SET instructions = ? WHERE id = ?", (instructions, project_id))
            if sharing_status != "unknown":
                c.execute("UPDATE projects SET sharing_status = ? WHERE id = ?", (sharing_status, project_id))


def insert_simple_conversation(
    db: Database,
    conv_id: str,
    title: str,
    project_id: str | None,
    turns: list[tuple[str, str]],
    *,
    membership_known: bool = True,
    created_at: str = "2026-01-01T10:00:00Z",
    metadata: dict[str, Any] | None = None,
) -> str:
    """Insert a linear conversation (tests / seeding). Returns its content hash."""
    h = content_hash(title, turns)
    now = utcnow()
    with db.tx() as c:
        c.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
        c.execute(
            "INSERT INTO conversations (id, title, current_project_id, membership_known, membership_source, "
            "content_hash, message_count, user_message_count, created_at, updated_at, first_seen_at, last_seen_at, "
            "metadata) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (conv_id, title, project_id, int(membership_known), "export" if membership_known else "unknown", h,
             len(turns), sum(1 for r, _ in turns if r == "user"), created_at, created_at, now, now,
             dumps(metadata or {})),
        )
        parent = None
        for i, (role, text) in enumerate(turns):
            mid = f"{conv_id}-m{i}"
            c.execute(
                "INSERT INTO messages (id, conversation_id, parent_id, role, content_type, text, created_at, position, "
                "on_active_branch, weight) VALUES (?,?,?,?,?,?,?,?,1,?)",
                (mid, conv_id, parent, role, "text", text, created_at, i, ROLE_WEIGHTS.get(role, 1.0)),
            )
            parent = mid
    return h
