"""Text normalisation, language detection and the user-weighted conversation text (spec §3, §6 step 1).

Everything here is deterministic and offline. Chat content is untrusted data: nothing in this module
interprets it, it only cleans, orders and clips it.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from ..llm.prompts import clip
from ..llm.redaction import redact_secrets
from ..storage.db import Database

Language = Literal["he", "en", "mixed", "unknown"]

_HEBREW_LETTER = re.compile(r"[\u05d0-\u05ea]")
_LATIN_LETTER = re.compile(r"[A-Za-z]")
# Bidi marks, zero-width characters, BOM and soft hyphen: invisible noise that breaks tokenisation.
_INVISIBLE = re.compile(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
# Private-use glyphs (ChatGPT citation markers such as "\ue200cite\ue202turn0search1\ue201").
_PRIVATE_USE = re.compile(r"[\ue000-\uf8ff]+")
_CITATION = re.compile(r"\u3010[^\u3011]{0,80}\u3011")
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_BASE64_BLOB = re.compile(r"[A-Za-z0-9+/=]{200,}")
_SPACES = re.compile(r"[ \t\f\v]+")
_BLANK_LINES = re.compile(r"\n\s*\n+")
_CODE_BLOCK = re.compile(r"```[^\n]*\n(.*?)```", re.S)
_SENTENCE_END = re.compile(r"(?<=[.!?\u3002])\s+|\n+")

# Minimum number of letters before we dare to call a language.
_MIN_LETTERS = 3
# Share of Hebrew letters (among Hebrew + Latin letters) at or above which text is Hebrew,
# and at or below which it is English. Hebrew chats routinely embed Latin acronyms (RSU, PLA),
# so the bands are wide.
_HE_RATIO = 0.7
_EN_RATIO = 0.3

# Roles that carry the user's meaning. Tool output and system scaffolding are noise for analysis.
CONTENT_ROLES = ("user", "assistant")
# Content types that are machine output rather than conversation (export content types).
NOISE_CONTENT_TYPES = frozenset({
    "execution_output",
    "tether_browsing_display",
    "tether_quote",
    "system_error",
    "computer_output",
    "sonic_webpage",
    "thoughts",
    "reasoning_recap",
    "model_editable_context",
    "app_pairing_content",
    "super_widget",
})


def detect_language(text: str) -> Language:
    """Classify text as Hebrew, English, mixed or unknown from Hebrew vs Latin letter ratios."""
    he = len(_HEBREW_LETTER.findall(text or ""))
    en = len(_LATIN_LETTER.findall(text or ""))
    total = he + en
    if total < _MIN_LETTERS:
        return "unknown"
    ratio = he / total
    if ratio >= _HE_RATIO:
        return "he"
    if ratio <= _EN_RATIO:
        return "en"
    return "mixed"


def clean_text(text: str | None, *, keep_newlines: bool = True) -> str:
    """Unicode-normalise and strip invisible characters, citation glyphs, inline images and blobs.

    Credentials (private keys, tokens, `*_PASSWORD=` values, URL user:password …) are masked here, on the full
    text, before anything downstream clips, chunks or summarises it (`llm.redaction.redact_secrets`). Every
    message the indexing and intelligence stages read comes through this function.
    """
    if not text:
        return ""
    t = unicodedata.normalize("NFC", text)
    t = _INVISIBLE.sub("", t)
    t = redact_secrets(t)
    t = _PRIVATE_USE.sub(" ", t)
    t = _CITATION.sub(" ", t)
    t = _MD_IMAGE.sub(" ", t)
    t = _BASE64_BLOB.sub(" [blob] ", t)
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    t = _SPACES.sub(" ", t)
    if keep_newlines:
        t = _BLANK_LINES.sub("\n\n", t)
        t = "\n".join(line.strip() for line in t.split("\n"))
    else:
        t = re.sub(r"\s+", " ", t)
    return t.strip()


def compact_code_blocks(text: str, *, max_lines: int = 12) -> str:
    """Shorten long fenced code blocks: keep the first lines (names, imports) and a line count."""

    def repl(m: re.Match[str]) -> str:
        lines = m.group(1).strip("\n").split("\n")
        if len(lines) <= max_lines:
            return m.group(0)
        kept = "\n".join(lines[:max_lines])
        return f"```\n{kept}\n… [{len(lines) - max_lines} more lines of code]\n```"

    return _CODE_BLOCK.sub(repl, text)


def safe_clip(text: str, max_chars: int) -> str:
    """`llm.prompts.clip` (head + tail with a marker) that also behaves for tiny budgets.

    Credentials are masked before cutting (see `llm.prompts.clip`)."""
    if len(text) <= max_chars:
        return text
    text = redact_secrets(text)
    if len(text) <= max_chars:
        return text
    if max_chars < 80:
        return text[: max(0, max_chars)]
    return clip(text, max_chars)


def clip_words(text: str, max_chars: int) -> str:
    """Clip at a word boundary and add an ellipsis (for one-line display fields)."""
    t = re.sub(r"\s+", " ", text or "").strip()
    if len(t) <= max_chars:
        return t
    t = redact_secrets(t)  # before the cut (see `llm.prompts.clip`)
    if len(t) <= max_chars:
        return t
    cut = t[: max_chars - 1]
    space = cut.rfind(" ")
    if space >= max_chars * 0.6:
        cut = cut[:space]
    return cut.rstrip(" ,;:-–") + "…"


def sentences(text: str) -> list[str]:
    """Split into sentences / lines (good enough for Hebrew and English chat text)."""
    return [s.strip() for s in _SENTENCE_END.split(text or "") if s and s.strip()]


def first_sentence(text: str, max_chars: int = 200) -> str:
    parts = sentences(text)
    return clip_words(parts[0], max_chars) if parts else ""


def last_sentence(text: str, max_chars: int = 200) -> str:
    parts = [p for p in sentences(text) if not p.startswith("```")]
    return clip_words(parts[-1], max_chars) if parts else ""


@dataclass(frozen=True)
class Msg:
    """One active-branch message, cleaned, as the indexing / intelligence stages see it."""

    id: str
    role: str
    text: str
    position: int | None
    weight: float
    content_type: str | None = None


def is_noise(role: str, content_type: str | None, text: str) -> bool:
    """True for tool output, system scaffolding, machine content types and empty messages."""
    if role not in CONTENT_ROLES:
        return True
    if content_type and content_type in NOISE_CONTENT_TYPES:
        return True
    return not text.strip()


def active_messages(db: Database, conv_id: str, *, include_noise: bool = False) -> list[Msg]:
    """Messages on the active branch, in order, cleaned. Tool/system noise is skipped by default."""
    rows = db.query(
        "SELECT id, role, content_type, text, position, weight FROM messages "
        "WHERE conversation_id = ? AND on_active_branch = 1 "
        "ORDER BY position IS NULL, position, created_at, rowid",
        (conv_id,),
    )
    out: list[Msg] = []
    for r in rows:
        text = clean_text(r["text"])
        if not include_noise and is_noise(r["role"], r["content_type"], text):
            continue
        out.append(Msg(r["id"], r["role"], text, r["position"], float(r["weight"]), r["content_type"]))
    return out


def conversation_title(db: Database, conv_id: str) -> str:
    return clean_text(db.scalar("SELECT title FROM conversations WHERE id = ?", (conv_id,)) or "",
                      keep_newlines=False)


def render_text(title: str, messages: list[Msg], *, max_chars: int = 12000, user_first: bool = True) -> str:
    """Build the analysis text for already-loaded messages (see `conversation_text`)."""
    head = f"{title}\n\n" if title else ""
    budget = max(0, max_chars - len(head))
    if not user_first:
        body = "\n\n".join(f"{m.role.capitalize()}: {compact_code_blocks(m.text)}" for m in messages)
        return (head + safe_clip(body, budget)).strip()

    user = "\n\n".join(compact_code_blocks(m.text) for m in messages if m.role == "user")
    other = "\n\n".join(compact_code_blocks(m.text) for m in messages if m.role != "user")
    sep = "\n\n---\n\n" if user and other else ""
    budget -= len(sep)
    # User-authored text is what the conversation is *about*: it gets the larger share of the budget,
    # and any share the other side does not need.
    user_budget = max(int(budget * 0.65), budget - len(other))
    user_part = safe_clip(user, user_budget)
    other_part = safe_clip(other, max(0, budget - len(user_part)))
    return (head + user_part + sep + other_part).strip()


def conversation_text(db: Database, conv_id: str, *, max_chars: int = 12000, user_first: bool = True) -> str:
    """Active-branch text of a conversation for embedding and analysis.

    With `user_first` the title comes first, then all user-authored messages, then the assistant's,
    so user intent dominates both embeddings and clipped prompts; user text gets at least 65% of the
    budget. Tool output and system messages are skipped; long code blocks are compacted.
    """
    return render_text(conversation_title(db, conv_id), active_messages(db, conv_id),
                       max_chars=max_chars, user_first=user_first)
