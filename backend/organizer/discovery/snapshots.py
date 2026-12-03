"""Immutable membership snapshots: what the source said at one point in time (spec §3, §12).

A snapshot records, per conversation, the content hash and the project membership *as the source stated it*
(`membership_known = 0` when the source was silent). Snapshots are never updated after creation; the executor
verifies postconditions and the reconciler detects drift by comparing them.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterable
from typing import NamedTuple

from ..storage.db import Database, new_id, utcnow


class SnapshotRow(NamedTuple):
    conversation_id: str
    content_hash: str
    project_id: str | None
    membership_known: bool
    update_time: str | None = None
    observed: bool = True  # False: repeated from earlier evidence, never used to verify plan items


def snapshot_checksum(rows: Iterable[SnapshotRow]) -> str:
    """sha256 over sorted (conversation id, content hash, project id, membership known) rows."""
    h = hashlib.sha256()
    for r in sorted(rows, key=lambda r: r.conversation_id):
        h.update(f"{r.conversation_id}\x1f{r.content_hash}\x1f{r.project_id or ''}\x1f{int(r.membership_known)}\x1e"
                 .encode())
    return "sha256:" + h.hexdigest()


def create_snapshot(
    db: Database,
    import_id: str | None,
    *,
    source: str,
    is_complete: bool,
    rows: Iterable[SnapshotRow] | None = None,
) -> str:
    """Create a snapshot and its `snapshot_conversations` rows. Returns the snapshot id.

    `rows` lists exactly what the source reported. When omitted, the snapshot is taken from the local
    `conversations` table (rows not flagged `missing_in_source`), which is useful for provider listings and
    tests. `is_complete` must be True only when the listing is known to be the whole inventory.
    """
    if rows is None:
        rows = [
            SnapshotRow(r["id"], r["content_hash"], r["current_project_id"] if r["membership_known"] else None,
                        bool(r["membership_known"]), r["updated_at"])
            for r in db.query(
                "SELECT id, content_hash, current_project_id, membership_known, updated_at FROM conversations "
                "WHERE missing_in_source = 0"
            )
        ]
    rows = list({r.conversation_id: r for r in rows}.values())  # one row per conversation (last wins)
    sid = new_id("snap")
    projects = {r.project_id for r in rows if r.project_id}
    with db.tx() as c:
        c.execute(
            "INSERT INTO snapshots (id, created_at, import_id, source, is_complete, conversation_count, "
            "project_count, checksum) VALUES (?,?,?,?,?,?,?,?)",
            (sid, utcnow(), import_id, source, int(bool(is_complete)), len(rows), len(projects),
             snapshot_checksum(rows)),
        )
        c.executemany(
            "INSERT INTO snapshot_conversations (snapshot_id, conversation_id, content_hash, project_id, "
            "membership_known, update_time, observed) VALUES (?,?,?,?,?,?,?)",
            [(sid, r.conversation_id, r.content_hash, r.project_id, int(bool(r.membership_known)), r.update_time,
              int(bool(r.observed))) for r in rows],
        )
    return sid


def latest_snapshot(db: Database, *, complete_only: bool = False) -> sqlite3.Row | None:
    """The newest snapshot (optionally only complete ones), or None."""
    where = "WHERE is_complete = 1" if complete_only else ""
    return db.one(f"SELECT * FROM snapshots {where} ORDER BY created_at DESC, rowid DESC LIMIT 1")  # noqa: S608


def get_snapshot(db: Database, snapshot_id: str) -> sqlite3.Row | None:
    return db.one("SELECT * FROM snapshots WHERE id = ?", (snapshot_id,))


def list_snapshots(db: Database, *, limit: int = 50) -> list[sqlite3.Row]:
    return db.query("SELECT * FROM snapshots ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))


def membership_in_snapshot(db: Database, snapshot_id: str, conversation_id: str) -> tuple[bool, str | None]:
    """(known, project_id) for a conversation in a snapshot. Absent conversation -> (False, None)."""
    row = db.one(
        "SELECT project_id, membership_known FROM snapshot_conversations WHERE snapshot_id = ? AND conversation_id = ?",
        (snapshot_id, conversation_id),
    )
    if row is None or not row["membership_known"]:
        return False, None
    return True, row["project_id"]


def snapshot_rows(db: Database, snapshot_id: str) -> dict[str, SnapshotRow]:
    """All rows of a snapshot keyed by conversation id."""
    return {
        r["conversation_id"]: SnapshotRow(r["conversation_id"], r["content_hash"], r["project_id"],
                                          bool(r["membership_known"]), r["update_time"], bool(r["observed"]))
        for r in db.query(
            "SELECT conversation_id, content_hash, project_id, membership_known, update_time, observed "
            "FROM snapshot_conversations WHERE snapshot_id = ?", (snapshot_id,))
    }
