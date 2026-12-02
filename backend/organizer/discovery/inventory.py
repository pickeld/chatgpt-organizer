"""Inventory counts (spec §3, §15) used by `/api/stats`. Real counts only; unknown stays unknown.

Conversations flagged `missing_in_source` (absent from the latest complete export) are excluded from the
conversation counts and reported separately as `conversations_missing_in_source`.
"""

from __future__ import annotations

from typing import Any

from ..storage.db import Database

LANGUAGES = ("he", "en", "mixed", "unknown")


def project_conversation_counts(db: Database) -> dict[str, int]:
    """Active project id -> number of present conversations assigned to it (0 for empty projects)."""
    rows = db.query(
        "SELECT p.id, COUNT(c.id) AS n FROM projects p "
        "LEFT JOIN conversations c ON c.current_project_id = p.id AND c.missing_in_source = 0 "
        "WHERE p.is_active = 1 GROUP BY p.id"
    )
    return {r["id"]: r["n"] for r in rows}


def inventory_stats(db: Database) -> dict[str, Any]:
    """Project and conversation inventory counts.

    Keys: projects_total, projects_named, projects_unnamed, projects_empty, conversations_total, assigned,
    unassigned (membership known: no project), membership_unknown, archived, conversations_missing_in_source,
    languages {he, en, mixed, unknown}.
    """
    p = db.one(
        "SELECT COUNT(*) AS total, COALESCE(SUM(name_known = 1), 0) AS named FROM projects WHERE is_active = 1"
    )
    counts = project_conversation_counts(db)
    c = db.one(
        "SELECT COUNT(*) AS total, "
        "COALESCE(SUM(current_project_id IS NOT NULL), 0) AS assigned, "
        "COALESCE(SUM(current_project_id IS NULL AND membership_known = 1), 0) AS unassigned, "
        "COALESCE(SUM(current_project_id IS NULL AND membership_known = 0), 0) AS unknown, "
        "COALESCE(SUM(is_archived = 1), 0) AS archived "
        "FROM conversations WHERE missing_in_source = 0"
    )
    missing = db.scalar("SELECT COUNT(*) FROM conversations WHERE missing_in_source = 1") or 0
    languages = dict.fromkeys(LANGUAGES, 0)
    for r in db.query(
        "SELECT COALESCE(language, 'unknown') AS lang, COUNT(*) AS n FROM conversations "
        "WHERE missing_in_source = 0 GROUP BY 1"
    ):
        key = r["lang"] if r["lang"] in languages else "unknown"
        languages[key] += r["n"]
    return {
        "projects_total": p["total"],
        "projects_named": p["named"],
        "projects_unnamed": p["total"] - p["named"],
        "projects_empty": sum(1 for n in counts.values() if n == 0),
        "conversations_total": c["total"],
        "assigned": c["assigned"],
        "unassigned": c["unassigned"],
        "membership_unknown": c["unknown"],
        "archived": c["archived"],
        "conversations_missing_in_source": missing,
        "languages": languages,
    }
