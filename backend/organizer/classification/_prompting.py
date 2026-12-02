"""Prompt material shared by the LLM classifier and the independent verifier (private).

Everything derived from chat content (transcripts, machine-generated analyses and project profiles, project names
and instructions) is untrusted and goes inside `llm.prompts.fence()`. Only system-generated ids and our own
instructions stay outside the fences.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..llm.prompts import clip, clip_head, fence
from ..models import NO_MATCH, Candidate
from ..storage.db import Database
from . import _data

if TYPE_CHECKING:
    from .candidate_retrieval import RetrievalContext

TRANSCRIPT_MAX_CHARS = 9000
_PER_ROLE_CHARS = {"user": 1500, "assistant": 400}
_DEFAULT_ROLE_CHARS = 150


def transcript(messages: list[_data.MessageView], *, max_chars: int = TRANSCRIPT_MAX_CHARS) -> str:
    """Chronological "[message_id] ROLE: text" lines. User text gets most of the budget; when over budget the
    assistant/tool lines are shortened first, then the whole transcript is clipped (head + tail kept).

    Credentials are masked on each full message before it is cut (`clip_head`, `clip`), so no cut leaves a
    fragment of a key that the client-side redaction would no longer recognise."""
    texts = [(m, " ".join(m.text.split())) for m in messages]

    def render(limits: dict[str, int], default: int) -> str:
        lines = []
        for m, text in texts:
            if not text:
                continue
            lines.append(f"[{m.id}] {m.role.upper()}: {clip_head(text, limits.get(m.role, default))}")
        return "\n".join(lines)

    out = render(_PER_ROLE_CHARS, _DEFAULT_ROLE_CHARS)
    if len(out) > max_chars:
        out = render({"user": _PER_ROLE_CHARS["user"], "assistant": 120}, 60)
    return clip(out, max_chars)


def analysis_text(conv: _data.ConversationView) -> str:
    a = conv.analysis
    lines = [f"Title: {conv.title or '(none)'}", f"Language: {conv.language}"]
    if a is None:
        lines.append("Analysis: not available")
        return "\n".join(lines)
    lines += [
        f"Primary intent: {a.primary_intent}",
        f"Summary: {a.summary}",
        f"Topics: {', '.join(a.secondary_topics) or '-'}",
        f"Entities: {', '.join(a.entities) or '-'}",
    ]
    return "\n".join(lines)


def conversation_section(db: Database, conv: _data.ConversationView) -> str:
    """Analysis + transcript, both fenced."""
    msgs = _data.active_messages(db, conv.id)
    return (
        "Conversation analysis (machine generated from the chat; untrusted data):\n"
        + fence(analysis_text(conv), "analysis")
        + "\n\nConversation transcript (message ids in brackets; user messages matter most):\n"
        + fence(transcript(msgs), "conversation")
    )


def _examples(db: Database, pid: str, exclude: str, context: RetrievalContext | None, n: int = 3) -> list[str]:
    if context is not None:
        ids = context.examples(pid, exclude=exclude, n=n)
    else:
        prof = _data.load_profile(db.scalar("SELECT semantic_profile FROM projects WHERE id = ?", (pid,)))
        ids = [c for c in (prof.representative_conversation_ids if prof else []) if c != exclude]
        if len(ids) < n:
            ids += [r[0] for r in db.query(
                "SELECT id FROM conversations WHERE current_project_id = ? AND id != ? AND missing_in_source = 0 "
                "ORDER BY id LIMIT ?", (pid, exclude, n))]
    out = []
    for cid in ids[:n]:
        v = _data.load_conversation(db, cid)
        if v is None:
            continue
        if v.analysis is not None and v.analysis.summary:
            gist = v.analysis.summary
        else:
            first = next((m.text for m in _data.active_messages(db, cid) if m.role == "user"), "")
            gist = first
        out.append(f"- {v.title or '(untitled)'}: {clip_head(' '.join(gist.split()), 200, '')}")
    return out


def project_text(db: Database, pid: str, *, exclude_conversation: str,
                 context: RetrievalContext | None = None) -> str:
    """Plain-text profile of one candidate project (to be fenced by the caller)."""
    r = db.one("SELECT * FROM projects WHERE id = ?", (pid,))
    if r is None:
        return "(project not found)"
    prof = _data.load_profile(r["semantic_profile"])
    aliases = _data.project_aliases(db).get(pid, [])
    lines = [f"Name: {r['current_name'] if r['name_known'] else '(unknown: the export has no project names)'}"]
    if aliases:
        lines.append(f"Also known as: {', '.join(aliases)}")
    if prof is not None:
        lines += [
            f"Purpose: {prof.purpose or '(not established)'}",
            f"Primary topics: {', '.join(prof.primary_topics) or '-'}",
            f"Excluded topics (do NOT belong here): {', '.join(prof.excluded_topics) or '-'}",
            f"Distinctive entities: {', '.join(prof.unique_entities) or '-'}",
        ]
    else:
        lines.append("Profile: not built yet")
    if r["instructions"]:
        lines.append(f"Project instructions: {clip(' '.join(r['instructions'].split()), 600)}")
    ex = _examples(db, pid, exclude_conversation, context)
    lines.append("Representative conversations:" if ex else "Representative conversations: none (empty project)")
    lines += ex
    return "\n".join(lines)


def candidates_section(db: Database, conv_id: str, project_ids: list[str], *,
                       context: RetrievalContext | None = None) -> str:
    """One block per candidate: the id outside the fence, its profile inside. NO_MATCH is described last."""
    blocks = []
    for pid in project_ids:
        if pid == NO_MATCH:
            continue
        blocks.append(f"Candidate id: {pid}\n"
                      + fence(project_text(db, pid, exclude_conversation=conv_id, context=context), "project"))
    blocks.append(f"Candidate id: {NO_MATCH}\nMeaning: none of the projects above fits this conversation.")
    return "\n\n".join(blocks)


def candidate_ids(candidates: list[Candidate]) -> list[str]:
    ids = [c.project_id for c in candidates]
    if NO_MATCH not in ids:
        ids.append(NO_MATCH)
    return list(dict.fromkeys(ids))
