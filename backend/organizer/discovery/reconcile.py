"""Membership reconciliation between snapshots: drift detection for incremental sync (spec §3, P9).

`compare_snapshots(old, new)` reports conversations that moved between projects, that appeared, that are
missing (only trustworthy when the new snapshot is complete), whose content changed, and whose membership
became known or unknown. It never changes state.
"""

from __future__ import annotations

from typing import Any

from ..storage.db import Database
from .snapshots import get_snapshot, snapshot_rows


class SnapshotNotFound(LookupError):
    pass


def compare_snapshots(db: Database, old_snapshot_id: str, new_snapshot_id: str) -> dict[str, Any]:
    """Diff two snapshots.

    Returns `{old_snapshot_id, new_snapshot_id, new_is_complete, moved: [{conversation_id, from_project_id,
    to_project_id}], new: [ids], missing: [ids], missing_reliable: bool, content_changed: [ids],
    membership_became_known: [ids], membership_became_unknown: [ids], counts: {...}}`.
    `missing` lists conversations absent from the new snapshot; it only means "gone from the source" when
    `missing_reliable` (the new snapshot is complete).
    """
    old_meta, new_meta = get_snapshot(db, old_snapshot_id), get_snapshot(db, new_snapshot_id)
    if old_meta is None or new_meta is None:
        raise SnapshotNotFound("snapshot not found")
    old, new = snapshot_rows(db, old_snapshot_id), snapshot_rows(db, new_snapshot_id)
    moved: list[dict[str, Any]] = []
    content_changed: list[str] = []
    became_known: list[str] = []
    became_unknown: list[str] = []
    for cid in sorted(old.keys() & new.keys()):
        a, b = old[cid], new[cid]
        if a.content_hash != b.content_hash:
            content_changed.append(cid)
        if a.membership_known and b.membership_known:
            if a.project_id != b.project_id:
                moved.append({"conversation_id": cid, "from_project_id": a.project_id, "to_project_id": b.project_id})
        elif b.membership_known and not a.membership_known:
            became_known.append(cid)
        elif a.membership_known and not b.membership_known:
            became_unknown.append(cid)
    new_ids = sorted(new.keys() - old.keys())
    missing = sorted(old.keys() - new.keys())
    complete = bool(new_meta["is_complete"])
    return {
        "old_snapshot_id": old_snapshot_id,
        "new_snapshot_id": new_snapshot_id,
        "new_is_complete": complete,
        "moved": moved,
        "new": new_ids,
        "missing": missing,
        "missing_reliable": complete,
        "content_changed": content_changed,
        "membership_became_known": became_known,
        "membership_became_unknown": became_unknown,
        "counts": {
            "moved": len(moved), "new": len(new_ids), "missing": len(missing),
            "content_changed": len(content_changed), "membership_became_known": len(became_known),
            "membership_became_unknown": len(became_unknown),
        },
    }


def reconcile_latest(db: Database) -> dict[str, Any] | None:
    """Compare the two newest snapshots; None when fewer than two exist."""
    rows = db.query("SELECT id FROM snapshots ORDER BY created_at DESC, rowid DESC LIMIT 2")
    if len(rows) < 2:
        return None
    return compare_snapshots(db, rows[1]["id"], rows[0]["id"])


def membership_drift(db: Database, snapshot_id: str, expected: dict[str, str | None]) -> dict[str, Any]:
    """Check expected memberships (conversation id -> project id or None) against a snapshot.

    Returns `{matches: [ids], mismatches: [{conversation_id, expected, actual}], unknown: [ids]}`; `unknown`
    holds conversations absent from the snapshot or whose membership the snapshot does not state.
    Used before execution ("reconcile membership against a fresh snapshot") and for postcondition checks.
    """
    if get_snapshot(db, snapshot_id) is None:
        raise SnapshotNotFound("snapshot not found")
    rows = snapshot_rows(db, snapshot_id)
    out: dict[str, Any] = {"matches": [], "mismatches": [], "unknown": []}
    for cid, want in sorted(expected.items()):
        r = rows.get(cid)
        if r is None or not r.membership_known:
            out["unknown"].append(cid)
        elif r.project_id == want:
            out["matches"].append(cid)
        else:
            out["mismatches"].append({"conversation_id": cid, "expected": want, "actual": r.project_id})
    return out
