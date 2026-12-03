"""Human labels: the review queue, review decisions and label import (spec §17).

Review decisions are stored in ``review_decisions``; every decision except ``skip`` also upserts a calibration
label (``labels.source = 'review'``). Labels with source ``review`` or ``import`` are human ground truth and the
only ones allowed in held-out sets; ``weak_membership`` labels (existing project membership) may be used for
training only.

Errors: an unknown conversation raises ``LookupError``; an invalid action or project id raises ``ValueError``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..classification import _data
from ..classification.results import ERROR_NOTE, latest_row, result_from_row
from ..models import NO_MATCH
from ..storage.db import Database, loads, new_id, utcnow

ACTIONS = ("accept", "choose", "no_match", "skip")
GOLD_SOURCES = ("review", "import")
PREVIEW_MESSAGES = 3
PREVIEW_CHARS = 300
MAX_IMPORT_ERRORS = 50

_QUEUE_WHERE = """
FROM classification_results r
JOIN conversations c ON c.id = r.conversation_id
WHERE r.is_latest = 1 AND r.decision = 'REVIEW'
  AND NOT EXISTS (
    SELECT 1 FROM review_decisions d
    WHERE d.conversation_id = r.conversation_id
      AND (d.result_id = r.id OR (d.result_id IS NULL AND d.created_at >= r.created_at)))
  AND NOT EXISTS (
    SELECT 1 FROM review_decisions d JOIN classification_results r2 ON r2.id = d.result_id
    WHERE d.conversation_id = r.conversation_id AND d.action != 'skip' AND r2.content_hash = r.content_hash)
"""


def _actor(reviewer: str) -> str:
    return reviewer if ":" in reviewer else f"user:{reviewer}"


def related_group_key(db: Database, conversation_id: str) -> str:
    """Conversations that must be split together share this key: an explicit ``group``/``group_key`` in the
    conversation metadata, else the conversation id itself."""
    conv = _data.load_conversation(db, conversation_id)
    if conv is not None:
        for k in ("group_key", "group"):
            v = conv.metadata.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return conversation_id


def upsert_label(db: Database, conversation_id: str, project_id: str | None, *, source: str,
                 dataset: str = "default", group_key: str | None = None) -> str:
    """Insert or replace the (conversation, dataset, source) label; returns the label id."""
    with db.tx() as c:
        row = c.execute("SELECT id FROM labels WHERE conversation_id = ? AND dataset = ? AND source = ?",
                        (conversation_id, dataset, source)).fetchone()
        if row is not None:
            c.execute("UPDATE labels SET project_id = ?, group_key = ?, created_at = ? WHERE id = ?",
                      (project_id, group_key, utcnow(), row["id"]))
            return str(row["id"])
        lid = new_id("lbl")
        c.execute("INSERT INTO labels (id, conversation_id, project_id, source, dataset, group_key, created_at) "
                  "VALUES (?,?,?,?,?,?,?)", (lid, conversation_id, project_id, source, dataset, group_key, utcnow()))
        return lid


def _preview(db: Database, conv_id: str) -> list[dict[str, Any]]:
    msgs = [m for m in _data.active_messages(db, conv_id) if m.role == "user" and m.text.strip()][:PREVIEW_MESSAGES]
    rows = {r["id"]: r for r in db.query(
        "SELECT id, created_at, content_type FROM messages WHERE conversation_id = ?", (conv_id,))}
    out = []
    for m in msgs:
        text = " ".join(m.text.split())
        r = rows.get(m.id)
        out.append({
            "id": m.id, "role": m.role,
            "text": text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS] + " …",
            "created_at": r["created_at"] if r is not None else None,
            "position": m.position,
            "content_type": r["content_type"] if r is not None else None,
        })
    return out


def review_queue(db: Database, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    """Open review items: latest results with decision REVIEW that nobody has decided on yet: no review decision
    on this result (or, for decisions without a result, none since it was created) and no non-skip decision for
    the same conversation content. A skip therefore only lasts until the next result. Highest score first.

    Items: ``{conversation: {...}, result: ClassificationResult dict, preview: [first user messages]}``; the API
    layer adds names and deep links.
    """
    total = int(db.scalar(f"SELECT COUNT(*) {_QUEUE_WHERE}") or 0)  # noqa: S608
    rows = db.query(
        f"SELECT r.* {_QUEUE_WHERE} ORDER BY COALESCE(r.confidence, r.raw_score) DESC, r.conversation_id "  # noqa: S608
        "LIMIT ? OFFSET ?", (max(0, int(limit)), max(0, int(offset))))
    items = []
    for r in rows:
        c = db.one("SELECT id, title, current_project_id, language, summary, created_at, updated_at, "
                   "message_count FROM conversations WHERE id = ?", (r["conversation_id"],))
        items.append({
            "conversation": dict(c) if c is not None else {"id": r["conversation_id"]},
            "result": result_from_row(r).model_dump(mode="json"),
            "preview": _preview(db, r["conversation_id"]),
        })
    return {"total": total, "items": items}


def next_review_item(db: Database, *, exclude: str | None = None) -> str | None:
    row = db.one(
        f"SELECT r.conversation_id {_QUEUE_WHERE} AND r.conversation_id != ? "  # noqa: S608
        "ORDER BY COALESCE(r.confidence, r.raw_score) DESC, r.conversation_id LIMIT 1", (exclude or "",))
    return row[0] if row is not None else None


class StaleResult(Exception):
    """The result the reviewer saw (``result_id``) is no longer the conversation's current result."""


def submit_review(db: Database, conversation_id: str, action: str, *, project_id: str | None = None,
                  reviewer: str, note: str | None = None, result_id: str | None = None) -> dict[str, Any]:
    """Record a reviewer's decision; accept/choose/no_match also become a calibration label.

    - ``accept``: the latest result's target is right (NO_MATCH when the result says NO_MATCH);
    - ``choose``: ``project_id`` (an existing project) is right;
    - ``no_match``: no project fits;
    - ``skip``: no label; the item leaves the queue until the conversation is classified again.

    ``result_id`` (optional) is the result the reviewer decided on: when it is no longer the latest one (a full
    pass replaced a preview, say), ``StaleResult`` is raised and nothing is written. The check and the write share
    one transaction. Returns ``{"ok": True, "label_id": str | None, "next_conversation_id": str | None}``.
    """
    if action not in ACTIONS:
        raise ValueError(f"unknown review action {action!r}; expected one of {', '.join(ACTIONS)}")
    if not reviewer or not reviewer.strip():
        raise ValueError("reviewer is required")
    if db.scalar("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)) is None:
        raise LookupError(f"conversation {conversation_id} not found")
    if action == "choose":
        if not project_id or project_id == NO_MATCH:
            raise ValueError("choose needs a project_id (use no_match for 'no project')")
        if db.scalar("SELECT 1 FROM projects WHERE id = ?", (project_id,)) is None:
            raise ValueError(f"unknown project {project_id}")
    note_clean = note.strip()[:2000] if note and note.strip() else None
    decision_id = new_id("rev")
    with db.tx() as c:
        latest = latest_row(db, conversation_id)
        if result_id is not None and (latest is None or latest["id"] != result_id):
            raise StaleResult("the suggestion changed since it was shown; reload the review item")
        label: str | None
        if action == "accept":
            if latest is None:
                raise ValueError("nothing to accept: the conversation has no classification result")
            if any(r.startswith(ERROR_NOTE) for r in loads(latest["decision_reasons"], []) or []):
                raise ValueError("nothing to accept: classification of this conversation failed; choose instead")
            label = latest["target_project_id"]
        elif action == "choose":
            label = project_id
        else:
            label = None
        c.execute(
            "INSERT INTO review_decisions (id, conversation_id, result_id, action, chosen_project_id, reviewer, "
            "note, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (decision_id, conversation_id, latest["id"] if latest is not None else None, action, label,
             reviewer, note_clean, utcnow()),
        )
        label_id = None
        if action != "skip":
            label_id = upsert_label(db, conversation_id, label, source="review",
                                    group_key=related_group_key(db, conversation_id))
    db.audit(_actor(reviewer), "review_decision", "conversation", conversation_id,
             {"action": action, "project_id": label, "label_id": label_id, "review_id": decision_id,
              "result_id": latest["id"] if latest is not None else None, "has_note": note_clean is not None})
    return {"ok": True, "label_id": label_id, "next_conversation_id": next_review_item(db, exclude=conversation_id)}


def label_stats(db: Database, *, dataset: str = "default") -> dict[str, Any]:
    """Label counts for the calibration page: ``{total, by_source: {source: n}, human}``."""
    by_source = {r["source"]: int(r["n"]) for r in db.query(
        "SELECT source, COUNT(*) AS n FROM labels WHERE dataset = ? GROUP BY source ORDER BY source", (dataset,))}
    human = int(db.scalar(
        f"SELECT COUNT(DISTINCT conversation_id) FROM labels WHERE dataset = ? "  # noqa: S608
        f"AND source IN ({','.join('?' * len(GOLD_SOURCES))})", (dataset, *GOLD_SOURCES)) or 0)
    return {"total": sum(by_source.values()), "by_source": by_source, "human": human}


def import_labels(db: Database, path: str | Path, *, dataset: str = "default",
                  actor: str = "system") -> dict[str, Any]:
    """Import JSONL lines ``{"conversation_id": str, "project_id": str | null, "group"?: str}``.

    ``project_id`` null (or "NO_MATCH") means no project fits. Unknown conversations / projects and malformed
    lines are skipped and reported (line numbers only, never content). Returns ``{imported, skipped, errors}``.
    """
    imported = skipped = 0
    errors: list[str] = []

    def bad(line_no: int, why: str) -> None:
        nonlocal skipped
        skipped += 1
        if len(errors) < MAX_IMPORT_ERRORS:
            errors.append(f"line {line_no}: {why}")

    projects = {r[0] for r in db.query("SELECT id FROM projects")}
    with Path(path).open(encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                bad(line_no, "not valid JSON")
                continue
            if not isinstance(obj, dict):
                bad(line_no, "not a JSON object")
                continue
            cid = obj.get("conversation_id")
            pid = obj.get("project_id")
            group = obj.get("group")
            if not isinstance(cid, str) or not cid:
                bad(line_no, "missing conversation_id")
                continue
            if db.scalar("SELECT 1 FROM conversations WHERE id = ?", (cid,)) is None:
                bad(line_no, "unknown conversation_id")
                continue
            if pid == NO_MATCH:
                pid = None
            if pid is not None and (not isinstance(pid, str) or pid not in projects):
                bad(line_no, "unknown project_id")
                continue
            if group is not None and not isinstance(group, str):
                bad(line_no, "group must be a string")
                continue
            upsert_label(db, cid, pid, source="import", dataset=dataset,
                         group_key=(group.strip() if group and group.strip() else related_group_key(db, cid)))
            imported += 1
    db.audit(actor, "labels_import", "labels", dataset, {"imported": imported, "skipped": skipped})
    return {"imported": imported, "skipped": skipped, "errors": errors}
