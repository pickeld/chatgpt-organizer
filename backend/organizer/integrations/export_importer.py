"""Official ChatGPT export importer (read-only path, spec §3, §11, §12).

The export is untrusted input. This module never extracts archive members to disk: members are read as
streams straight from the zip, sizes and member counts are bounded (`ImportLimits`), conversation files are
parsed one conversation at a time, and names inside the archive are never used as filesystem paths.

Public API (see docs/ARCHITECTURE.md and docs/EXPORT_FORMAT.md):

- `parse_export(path) -> ParsedExport`
- `import_export(db, path, *, actor, progress=None, source_name=None) -> ImportResult`
- `import_lock(db)` (one import / inbox sync at a time, across processes), `recover_interrupted_imports(db)`
- provider (live sync) imports: `import_conversations(db, batch, ...)` (one transaction) and `ProviderWriter`
  (one import, several committed write batches, one final snapshot)
- `apply_project_metadata(db, entries, *, actor) -> dict`
- `parse_project_sidecar(path) -> list[dict]`
- helpers: `parse_project_url`, `slug_to_name`, `project_membership`, `parse_conversation`, `iter_json_array`
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import re
import sqlite3
import stat
import threading
import unicodedata
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import IO, Any, TypedDict
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:  # pragma: no cover - not POSIX: the import lock is then per process only
    fcntl = None  # type: ignore[assignment]

from ..discovery.hashing import ROLE_WEIGHTS, content_hash
from ..discovery.snapshots import SnapshotRow, create_snapshot, snapshot_rows
from ..models import ParsedConversation, ParsedExport, ParsedMessage, ParsedProject, SharingStatus
from ..storage.db import Database, dumps, loads, new_id, utcnow
from ..storage.repo import upsert_project

log = logging.getLogger(__name__)

Progress = Callable[[float, str], None] | None

CONVERSATION_FILE_RE = re.compile(r"^conversations(?:-(\d+))?\.json$")
PROJECT_ID_RE = re.compile(r"^g-p-[A-Za-z0-9]{1,64}$")
_PROJECT_ID_WITH_SLUG_RE = re.compile(r"^(g-p-[0-9a-fA-F]{32})-([A-Za-z0-9][A-Za-z0-9-]*)$")
_URL_PROJECT_RE = re.compile(r"^/g/(g-p-[0-9a-fA-F]{32})(?:-([A-Za-z0-9-]*))?(?:/(?:project|c/[A-Za-z0-9-]+))?/?$")
_CHATGPT_HOSTS = {"chatgpt.com", "www.chatgpt.com", "chat.openai.com"}
_ROLES = {"user", "assistant", "system", "tool"}

# Content types whose text is analysed, skipped (but counted), or handled specially.
_SKIPPED_CONTENT_TYPES = {
    "tether_browsing_display",  # browsing UI summary, not conversation text
    "thoughts",  # model reasoning (counted, not analysed)
    "reasoning_recap",  # "Thought for 5s"
    "system_error",
    "user_editable_context",  # custom instructions: never imported as messages
    "model_editable_context",  # memory / model context
    "real_time_user_audio_video_asset_pointer",
}
_KNOWN_CONTENT_TYPES = _SKIPPED_CONTENT_TYPES | {
    "text",
    "multimodal_text",
    "code",
    "execution_output",
    "tether_quote",
    "sonic_webpage",
}


class ExportError(ValueError):
    """The file is not a usable ChatGPT export (wrong format, malformed JSON, ...)."""


class UnsafeExportError(ExportError):
    """The file was rejected by a safety limit (zip-slip names, size, member count, zip/JSON bombs)."""


@dataclass(frozen=True)
class ImportLimits:
    """Safety limits applied to every export. Defaults suit a large personal export."""

    max_archive_bytes: int = 4 * 1024**3  # size of the uploaded file itself
    max_uncompressed_bytes: int = 2 * 1024**3  # sum of declared member sizes
    max_members: int = 100_000
    max_compression_ratio: float = 200.0  # zip bomb guard (members larger than ratio_min_bytes)
    ratio_min_bytes: int = 10 * 1024**2
    max_conversation_file_bytes: int = 1024**3  # one conversations*.json (or a bare JSON file)
    max_conversation_bytes: int = 256 * 1024**2  # one conversation object inside the array
    max_aux_json_bytes: int = 64 * 1024**2  # export_manifest.json, conversation_asset_file_names.json
    max_conversations: int = 500_000
    read_chunk_bytes: int = 1024**2


DEFAULT_LIMITS = ImportLimits()
PRESCAN_SHARE = 0.3  # share of the reader's progress spent on the validating first pass
IMPORT_BATCH_CONVERSATIONS = 200  # conversations written per transaction (other writers run in between)
IMPORT_BATCH_MESSAGES = 20_000


class ImportStats(TypedDict, total=False):
    conversations_new: int
    conversations_changed: int
    conversations_unchanged: int
    conversations_missing: int
    projects_new: int
    projects_total: int
    conversations_in_export: int
    membership_changed: int
    missing_marked: bool
    export_complete: bool
    duplicates: int
    messages_imported: int
    conversations_stale: int
    missing_protected: int
    conversations_carried: int
    conversations_unobserved: int
    listed_not_imported: int
    projects_updated: int
    content: dict[str, Any]


class ImportResult(TypedDict):
    """Return value of `import_export` (a plain dict at runtime; see docs/ARCHITECTURE.md)."""

    import_id: str
    snapshot_id: str
    stats: ImportStats
    warnings: list[str]
    missing_fields: dict[str, int]


# --------------------------------------------------------------------------- small helpers


def _to_iso(value: Any) -> str | None:
    """Epoch seconds (float/int/numeric string) or an ISO string -> ISO-8601 UTC 'YYYY-MM-DDTHH:MM:SSZ'."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, int | float):
            ts = float(value)
        elif isinstance(value, str):
            v = value.strip()
            if not v:
                return None
            try:
                ts = float(v)
            except ValueError:
                dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        else:
            return None
        if not math.isfinite(ts) or ts < 0:
            return None
        if ts > 1e11:  # milliseconds
            ts /= 1000.0
        return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (ValueError, OverflowError, OSError):
        return None


def _epoch(value: Any) -> float | None:
    """Best-effort numeric timestamp for ordering."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        try:
            return float(value) if math.isfinite(value) else None
        except OverflowError:  # an integer too large for a float
            return None
    iso = _to_iso(value)
    if iso is None:
        return None
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _raw_conversation_id(obj: Any) -> str | None:
    """The id `parse_conversation` would use, without parsing the rest."""
    if not isinstance(obj, dict):
        return None
    cid = obj.get("conversation_id") or obj.get("id")
    if not isinstance(cid, str) or not cid.strip():
        return None
    return cid.strip()


def _raw_update_epoch(obj: dict[str, Any]) -> float:
    """Ordering time of a raw conversation: update_time, else its newest message, else create_time."""
    ts = _epoch(obj.get("update_time"))
    if ts is not None:
        return ts
    mapping = obj.get("mapping")
    times: list[float] = []
    if isinstance(mapping, dict):
        for node in mapping.values():
            msg = node.get("message") if isinstance(node, dict) else None
            t = _epoch(msg.get("create_time")) if isinstance(msg, dict) else None
            if t is not None:
                times.append(t)
    if times:
        return max(times)
    return _epoch(obj.get("create_time")) or 0.0


def _strip_asset_scheme(pointer: str) -> str:
    for scheme in ("file-service://", "sediment://"):
        if pointer.startswith(scheme):
            return pointer[len(scheme):]
    return pointer


def _safe_progress(progress: Progress, frac: float, msg: str) -> None:
    if progress is None:
        return
    try:
        progress(max(0.0, min(1.0, frac)), msg)
    except Exception:  # noqa: S110 - a broken progress callback must not abort an import
        pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


# --------------------------------------------------------------------------- bounded streams + JSON


class _LimitedReader(io.RawIOBase):
    """Read-only wrapper that fails once more than `limit` bytes were read and counts bytes consumed."""

    def __init__(self, raw: IO[bytes], limit: int, what: str):
        self._raw = raw
        self._limit = limit
        self._what = what
        self.consumed = 0

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        data = self._raw.read(len(b))
        n = len(data)
        self.consumed += n
        if self.consumed > self._limit:
            raise UnsafeExportError(f"{self._what} exceeds the size limit ({self._limit} bytes)")
        b[:n] = data
        return n

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            super().close()


def _open_text(raw: IO[bytes], limit: int, what: str) -> tuple[io.TextIOWrapper, _LimitedReader]:
    limited = _LimitedReader(raw, limit, what)
    return io.TextIOWrapper(io.BufferedReader(limited), encoding="utf-8-sig", errors="strict"), limited


def iter_json_array(
    text: IO[str], *, chunk_chars: int = 1024**2, max_item_chars: int = DEFAULT_LIMITS.max_conversation_bytes
) -> Iterator[Any]:
    """Yield the elements of a top-level JSON array one at a time without loading the whole file.

    Each element is decoded with `json.JSONDecoder.raw_decode` from a sliding buffer, so memory is bounded by the
    largest single element (itself bounded by `max_item_chars`). Raises `ExportError` on malformed JSON and
    `UnsafeExportError` when an element is too large or nested too deeply.
    """
    decoder = json.JSONDecoder()
    buf = ""
    pos = 0
    eof = False

    def more(min_chars: int) -> bool:
        nonlocal buf, pos, eof
        if eof:
            return False
        chunk = text.read(max(chunk_chars, min_chars))
        if not chunk:
            eof = True
            return False
        buf = buf[pos:] + chunk
        pos = 0
        return True

    def skip_ws() -> str | None:
        nonlocal pos
        while True:
            while pos < len(buf) and buf[pos] in " \t\r\n":
                pos += 1
            if pos < len(buf):
                return buf[pos]
            if not more(chunk_chars):
                return None

    first = skip_ws()
    if first != "[":
        raise ExportError("expected a JSON array of conversations")
    pos += 1
    expect_value = True
    first_item = True
    while True:
        ch = skip_ws()
        if ch is None:
            raise ExportError("unexpected end of JSON array")
        if ch == "]" and (first_item or not expect_value):
            pos += 1
            break
        if not expect_value:
            if ch != ",":
                raise ExportError("malformed JSON array (expected ',' or ']')")
            pos += 1
            expect_value = True
            continue
        # decode one element, reading more input while it is incomplete
        while True:
            try:
                item, end = decoder.raw_decode(buf, pos)
            except json.JSONDecodeError as e:
                if len(buf) - pos > max_item_chars:
                    raise UnsafeExportError("a conversation in the export exceeds the size limit") from None
                if not more(len(buf) - pos):
                    raise ExportError(f"malformed JSON: {e.msg}") from None
                continue
            except RecursionError:
                raise UnsafeExportError("JSON nesting too deep") from None
            if end >= len(buf) and not eof and not isinstance(item, dict | list | str):
                # a bare number/literal may continue in the next chunk
                if more(len(buf) - pos):
                    continue
            break
        if end - pos > max_item_chars:
            raise UnsafeExportError("a conversation in the export exceeds the size limit")
        pos = end
        first_item = False
        expect_value = False
        yield item
    if skip_ws() is not None:
        raise ExportError("unexpected data after the JSON array")


def _load_small_json(raw: IO[bytes], limit: int, what: str) -> Any:
    text, _ = _open_text(raw, limit, what)
    with text:
        try:
            return json.loads(text.read())
        except json.JSONDecodeError as e:
            raise ExportError(f"{what}: malformed JSON ({e.msg})") from None
        except RecursionError:
            raise UnsafeExportError(f"{what}: JSON nesting too deep") from None
        except UnicodeDecodeError:
            raise ExportError(f"{what}: not UTF-8") from None


# --------------------------------------------------------------------------- conversation parsing


def project_membership(conv: dict[str, Any]) -> tuple[str | None, bool, str | None]:
    """(project_id, membership_known, custom_gpt_id) for one conversation object.

    Projects ("snorlax" gizmos) are identified by `conversation_template_id` (or a legacy conversation-level
    `gizmo_id`) starting with `g-p-`. Custom GPTs (`gizmo_type == "gpt"`) are not projects. Membership is known
    when the object carries `conversation_template_id` or `gizmo_type` (so a missing project means "none").
    """
    template = conv.get("conversation_template_id")
    gizmo_id = conv.get("gizmo_id")
    gizmo_type = conv.get("gizmo_type")
    project_id: str | None = None
    for cand in (template, gizmo_id):
        if isinstance(cand, str) and cand.startswith("g-p-") and PROJECT_ID_RE.match(cand):
            project_id = cand
            break
    custom_gpt: str | None = None
    if isinstance(gizmo_id, str) and gizmo_id.startswith("g-") and not gizmo_id.startswith("g-p-"):
        custom_gpt = gizmo_id
    elif gizmo_type == "gpt" and isinstance(template, str) and not template.startswith("g-p-"):
        custom_gpt = template
    known = project_id is not None or "conversation_template_id" in conv or "gizmo_type" in conv
    return project_id, known, custom_gpt


@dataclass
class ParseStats:
    """Counters accumulated while parsing (reported in import stats, never message bodies)."""

    content_types: Counter[str] = field(default_factory=Counter)
    unknown_content_types: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)
    missing_fields: Counter[str] = field(default_factory=Counter)
    custom_instructions_skipped: int = 0

    def copy(self) -> ParseStats:
        return ParseStats(Counter(self.content_types), Counter(self.unknown_content_types), Counter(self.skipped),
                          Counter(self.missing_fields), self.custom_instructions_skipped)

    def as_dict(self) -> dict[str, Any]:
        return {
            "content_types": dict(sorted(self.content_types.items())),
            "unknown_content_types": dict(sorted(self.unknown_content_types.items())),
            "skipped_messages": dict(sorted(self.skipped.items())),
            "custom_instructions_skipped": self.custom_instructions_skipped,
        }


def _attachment_from_part(part: dict[str, Any], asset_names: dict[str, str]) -> dict[str, Any]:
    pointer = part.get("asset_pointer")
    asset_id = _strip_asset_scheme(pointer) if isinstance(pointer, str) else None
    meta = part.get("metadata") if isinstance(part.get("metadata"), dict) else {}
    name = (asset_names.get(asset_id) if asset_id else None) or meta.get("file_name")
    out: dict[str, Any] = {"kind": part.get("content_type"), "asset_id": asset_id, "name": name}
    for k in ("size_bytes", "width", "height", "format"):
        if isinstance(part.get(k), int | float | str) and not isinstance(part.get(k), bool):
            out[k] = part[k]
    return {k: v for k, v in out.items() if v is not None}


def _extract_content(
    content: dict[str, Any], asset_names: dict[str, str], stats: ParseStats
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """Return (text, attachments, extra metadata) for a message `content` object."""
    ctype = content.get("content_type")
    ctype = ctype if isinstance(ctype, str) and ctype else "unknown"
    attachments: list[dict[str, Any]] = []
    extra: dict[str, Any] = {}
    texts: list[str] = []

    def parts_texts(parts: Any) -> None:
        if not isinstance(parts, list):
            return
        for p in parts:
            if isinstance(p, str):
                if p:
                    texts.append(p)
            elif isinstance(p, dict):
                pt = p.get("content_type")
                if pt == "image_asset_pointer":
                    texts.append("[image]")
                    attachments.append(_attachment_from_part(p, asset_names))
                elif pt == "audio_transcription":
                    if isinstance(p.get("text"), str) and p["text"]:
                        texts.append(p["text"])
                elif isinstance(pt, str) and pt.endswith("asset_pointer"):
                    attachments.append(_attachment_from_part(p, asset_names))
                elif isinstance(p.get("text"), str) and p["text"]:
                    texts.append(p["text"])

    if ctype in ("text", "multimodal_text"):
        parts_texts(content.get("parts"))
    elif ctype in ("code", "execution_output"):
        if isinstance(content.get("text"), str):
            texts.append(content["text"])
        if ctype == "code" and isinstance(content.get("language"), str) and content["language"] != "unknown":
            extra["language"] = content["language"]
    elif ctype in ("tether_quote", "sonic_webpage"):
        for k in ("title", "url", "text"):
            if isinstance(content.get(k), str) and content[k]:
                texts.append(content[k])
        if isinstance(content.get("url"), str):
            extra["url"] = content["url"]
    elif ctype in _SKIPPED_CONTENT_TYPES:
        pass
    else:
        stats.unknown_content_types[ctype] += 1
        if isinstance(content.get("text"), str) and content["text"]:
            texts.append(content["text"])
        parts_texts(content.get("parts"))
    return "\n".join(texts).strip(), attachments, extra


def _message_attachments(meta: dict[str, Any], asset_names: dict[str, str]) -> list[dict[str, Any]]:
    out = []
    raw = meta.get("attachments")
    for a in raw if isinstance(raw, list) else []:
        if not isinstance(a, dict):
            continue
        aid = a.get("id") if isinstance(a.get("id"), str) else None
        item = {
            "kind": "file",
            "asset_id": aid,
            "name": a.get("name") if isinstance(a.get("name"), str) else (asset_names.get(aid) if aid else None),
            "size_bytes": a.get("size") if isinstance(a.get("size"), int) else None,
            "mime_type": a.get("mime_type") if isinstance(a.get("mime_type"), str) else None,
        }
        out.append({k: v for k, v in item.items() if v is not None})
    return out


def _merge_attachments(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per asset id (an image part and metadata.attachments often describe the same file)."""
    merged: dict[str, dict[str, Any]] = {}
    out: list[dict[str, Any]] = []
    for a in items:
        aid = a.get("asset_id")
        if aid and aid in merged:
            for k, v in a.items():
                merged[aid].setdefault(k, v)
            continue
        item = dict(a)
        if aid:
            merged[aid] = item
        out.append(item)
    return out


def _children(node: dict[str, Any], mapping: dict[str, Any]) -> list[str]:
    ch = node.get("children")
    if not isinstance(ch, list):
        return []
    return [c for c in ch if isinstance(c, str) and c in mapping]


def _node_time(node: Any) -> float | None:
    if not isinstance(node, dict):
        return None
    msg = node.get("message")
    if not isinstance(msg, dict):
        return None
    return _epoch(msg.get("create_time"))


def _pick_leaf(mapping: dict[str, Any]) -> str | None:
    """Leaf with the latest message time (ties: deeper, then id) when `current_node` is missing."""
    best: tuple[float, int, str] | None = None
    for nid, node in mapping.items():
        if not isinstance(node, dict) or _children(node, mapping):
            continue
        # time of the leaf, or of its nearest timed ancestor
        t: float | None = None
        depth = 0
        cur: str | None = nid
        seen: set[str] = set()
        while cur is not None and cur in mapping and cur not in seen:
            seen.add(cur)
            if t is None:
                t = _node_time(mapping[cur])
            depth += 1
            parent = mapping[cur].get("parent") if isinstance(mapping[cur], dict) else None
            cur = parent if isinstance(parent, str) else None
        key = (t if t is not None else float("-inf"), depth, nid)
        if best is None or key > best:
            best = key
    return best[2] if best else None


def parse_conversation(
    obj: Any, *, asset_names: dict[str, str] | None = None, stats: ParseStats | None = None
) -> ParsedConversation | None:
    """Parse one raw conversation object. Returns None when it has no usable id."""
    stats = stats if stats is not None else ParseStats()
    asset_names = asset_names or {}
    if not isinstance(obj, dict):
        stats.missing_fields["conversation_object"] += 1
        return None
    cid = obj.get("conversation_id") or obj.get("id")
    if not isinstance(cid, str) or not cid.strip():
        stats.missing_fields["id"] += 1
        return None
    cid = cid.strip()

    title = obj.get("title") if isinstance(obj.get("title"), str) and obj.get("title").strip() else None
    if title is None:
        stats.missing_fields["title"] += 1
    for key in ("create_time", "update_time"):
        if obj.get(key) is None:
            stats.missing_fields[key] += 1
    if "conversation_template_id" not in obj:
        stats.missing_fields["conversation_template_id"] += 1

    mapping = obj.get("mapping")
    if not isinstance(mapping, dict):
        stats.missing_fields["mapping"] += 1
        mapping = {}
    mapping = {k: v for k, v in mapping.items() if isinstance(k, str) and isinstance(v, dict)}

    current = obj.get("current_node")
    inferred = False
    if not isinstance(current, str) or current not in mapping:
        if mapping:
            stats.missing_fields["current_node"] += 1
            inferred = True
        current = _pick_leaf(mapping)

    # active branch: walk current_node up through parents (cycle safe)
    active_path: list[str] = []
    seen: set[str] = set()
    cur: str | None = current
    while cur is not None and cur in mapping and cur not in seen:
        seen.add(cur)
        active_path.append(cur)
        parent = mapping[cur].get("parent")
        cur = parent if isinstance(parent, str) else None
    active_path.reverse()
    active_set = set(active_path)

    leaves = sum(1 for n in mapping.values() if not _children(n, mapping))
    branch_count = max(1, leaves)

    # parse every node once
    kept: dict[str, ParsedMessage] = {}
    used_ids: set[str] = set()
    attachments_all: list[dict[str, Any]] = []
    for nid, node in mapping.items():
        msg = node.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content") if isinstance(msg.get("content"), dict) else {}
        meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
        ctype = content.get("content_type") if isinstance(content.get("content_type"), str) else "unknown"
        stats.content_types[ctype] += 1
        author = msg.get("author") if isinstance(msg.get("author"), dict) else {}
        raw_role = author.get("role") if isinstance(author.get("role"), str) else None
        if ctype == "user_editable_context" or "user_context_message_data" in meta:
            stats.custom_instructions_skipped += 1
            stats.skipped["custom_instructions"] += 1
            continue
        if meta.get("is_visually_hidden_from_conversation"):
            stats.skipped["hidden"] += 1
            continue
        if ctype in _SKIPPED_CONTENT_TYPES:
            stats.skipped[ctype] += 1
            continue
        text, attachments, extra = _extract_content(content, asset_names, stats)
        attachments = _merge_attachments(attachments + _message_attachments(meta, asset_names))
        if not text:
            stats.skipped["system_empty" if raw_role == "system" else "empty"] += 1
            continue
        role = raw_role if raw_role in _ROLES else "tool"
        mid = msg.get("id") if isinstance(msg.get("id"), str) and msg.get("id") else nid
        if mid in used_ids:  # duplicate message id: fall back to the (unique) node id
            mid = nid if nid not in used_ids else f"{nid}#{len(used_ids)}"
        used_ids.add(mid)
        created = _to_iso(msg.get("create_time"))
        if created is None:
            stats.missing_fields["message.create_time"] += 1
        mmeta: dict[str, Any] = dict(extra)
        if attachments:
            mmeta["attachments"] = attachments
            attachments_all += [{**a, "message_id": mid} for a in attachments]
        if raw_role not in _ROLES:
            mmeta["original_role"] = raw_role
        if isinstance(meta.get("model_slug"), str):
            mmeta["model_slug"] = meta["model_slug"]
        recipient = msg.get("recipient")
        if isinstance(recipient, str) and recipient != "all":
            mmeta["recipient"] = recipient
        kept[nid] = ParsedMessage(
            id=mid,
            parent_id=None,
            role=role,
            author_name=author.get("name") if isinstance(author.get("name"), str) else None,
            content_type=ctype,
            text=text,
            created_at=created,
            on_active_branch=nid in active_set,
            metadata=mmeta,
        )

    # parent = nearest kept ancestor
    def kept_parent(nid: str) -> str | None:
        guard: set[str] = set()
        p = mapping[nid].get("parent")
        while isinstance(p, str) and p in mapping and p not in guard:
            guard.add(p)
            if p in kept:
                return kept[p].id
            p = mapping[p].get("parent")
        return None

    for nid, pm in kept.items():
        pm.parent_id = kept_parent(nid)

    active_msgs = [kept[n] for n in active_path if n in kept]
    for i, m in enumerate(active_msgs):
        m.position = i
    off_msgs = sorted(
        (m for n, m in kept.items() if n not in active_set),
        key=lambda m: (m.created_at or "", m.id),
    )

    times = [m.created_at for m in kept.values() if m.created_at]
    created_at = _to_iso(obj.get("create_time")) or (min(times) if times else None)
    updated_at = _to_iso(obj.get("update_time")) or (max(times) if times else created_at)

    project_id, membership_known, custom_gpt = project_membership(obj)
    archived = obj.get("is_archived")
    metadata: dict[str, Any] = {}
    for key in ("conversation_template_id", "gizmo_id", "gizmo_type", "is_starred", "conversation_origin",
                "async_status", "memory_scope", "default_model_slug"):
        v = obj.get(key)
        if isinstance(v, str | int | float | bool) and v is not None:
            metadata[key] = v
    if custom_gpt:
        metadata["custom_gpt_id"] = custom_gpt
    if attachments_all:
        metadata["attachments"] = attachments_all
    if inferred:
        metadata["active_branch_inferred"] = True

    return ParsedConversation(
        id=cid,
        title=title,
        created_at=created_at,
        updated_at=updated_at,
        project_id=project_id,
        membership_known=membership_known,
        is_archived=archived if isinstance(archived, bool) else None,
        default_model=obj.get("default_model_slug") if isinstance(obj.get("default_model_slug"), str) else None,
        messages=active_msgs + off_msgs,
        branch_count=branch_count,
        active_leaf_id=active_path[-1] if active_path else None,
        metadata=metadata,
    )


def active_hash(conv: ParsedConversation) -> str:
    """The content hash contract: title + (role, text) of the active branch, in order."""
    return content_hash(conv.title, [(m.role, m.text) for m in conv.messages if m.on_active_branch])


# --------------------------------------------------------------------------- reading an export file


@dataclass
class _Member:
    name: str
    index: int | None  # split index; None for conversations.json
    size: int
    opener: Callable[[], IO[bytes]]


def _unsafe_member_name(name: str) -> bool:
    if not name or "\x00" in name or "\\" in name:
        return True
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return True
    return any(part == ".." for part in name.split("/"))


def _asset_id_from_filename(basename: str) -> tuple[str, str] | None:
    """`file-<ID>-<name>.<ext>` (modern) / `file_<HEX>-<name>.<ext>` (legacy) -> (file id, name)."""
    if basename.startswith("file-"):
        parts = basename.split("-", 2)
        if len(parts) >= 2 and parts[1]:
            return f"file-{parts[1]}", (parts[2] if len(parts) == 3 else basename)
    elif basename.startswith("file_"):
        head, _, rest = basename.partition("-")
        return head, rest or basename
    return None


def _asset_names_from_json(data: Any) -> dict[str, str]:
    """Tolerant reader for conversation_asset_file_names.json (shape not publicly documented)."""
    out: dict[str, str] = {}

    def add(key: Any, name: Any) -> None:
        if isinstance(key, str) and isinstance(name, str) and key and name:
            out[_strip_asset_scheme(key)] = PurePosixPath(name.replace("\\", "/")).name

    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, str):
                add(k, v)
            elif isinstance(v, dict):
                add(k, v.get("file_name") or v.get("name") or v.get("filename"))
            elif isinstance(v, list):  # e.g. {conversation_id: [{asset_pointer, file_name}]}
                out.update(_asset_names_from_json(v))
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                key = item.get("asset_pointer") or item.get("file_id") or item.get("asset_id") or item.get("id")
                add(key, item.get("file_name") or item.get("name") or item.get("filename"))
    return out


class ExportReader:
    """Opens an export (zip or bare JSON), validates it, and streams parsed conversations.

    Use as a context manager. After `iter_conversations()` is exhausted, `complete`, `warnings`,
    `missing_fields`, `stats` and `projects()` describe what was read.
    """

    def __init__(self, path: str | Path, limits: ImportLimits = DEFAULT_LIMITS, *, display_name: str | None = None):
        self.path = Path(path)
        # The name the user gave the file. An upload is stored under a generated name, so the completeness
        # rule for a bare file ("only conversations.json is the whole export") must use the original name.
        shown = PurePosixPath((display_name or "").replace("\\", "/")).name
        self.display_name = shown or self.path.name
        self.limits = limits
        self.files_seen: list[str] = []
        self.warnings: list[str] = []
        self.completeness_issues: list[str] = []
        self.stats = ParseStats()
        self.asset_names: dict[str, str] = {}
        self.manifest_files: int | None = None
        self.duplicates = 0
        self._zip: zipfile.ZipFile | None = None
        self._members: list[_Member] = []
        self._projects: dict[str, int] = {}
        self._total = 0
        if not self.path.is_file():
            raise ExportError(f"export file not found: {self.path.name}")
        if self.path.stat().st_size > limits.max_archive_bytes:
            raise UnsafeExportError("export file exceeds the size limit")
        if zipfile.is_zipfile(self.path):
            self._open_zip()
        else:
            self._open_bare()

    # -- context manager ----------------------------------------------------
    def __enter__(self) -> ExportReader:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._zip is not None:
            self._zip.close()
            self._zip = None

    @property
    def missing_fields(self) -> dict[str, int]:
        return dict(sorted(self.stats.missing_fields.items()))

    @property
    def complete(self) -> bool:
        return not self.completeness_issues

    # -- opening ------------------------------------------------------------
    def _open_bare(self) -> None:
        name = self.display_name
        m = CONVERSATION_FILE_RE.match(name)
        size = self.path.stat().st_size
        if size > self.limits.max_conversation_file_bytes:
            raise UnsafeExportError("conversations file exceeds the size limit")
        self._members = [_Member(name, int(m.group(1)) if m and m.group(1) else None, size,
                                 lambda: self.path.open("rb"))]
        self.files_seen = [name]
        if name != "conversations.json":
            self.completeness_issues.append(
                f"single file '{name}' given; cannot tell whether it is the whole export")

    def _open_zip(self) -> None:
        lim = self.limits
        try:
            zf = zipfile.ZipFile(self.path)
        except zipfile.BadZipFile as e:
            raise ExportError("not a readable zip file") from e
        self._zip = zf
        infos = zf.infolist()
        if len(infos) > lim.max_members:
            raise UnsafeExportError(f"zip has too many members ({len(infos)} > {lim.max_members})")
        total = 0
        for info in infos:
            if _unsafe_member_name(info.filename):
                raise UnsafeExportError("zip contains an unsafe member path (absolute or '..')")
            mode = info.external_attr >> 16
            if mode and stat.S_ISLNK(mode):
                raise UnsafeExportError("zip contains a symbolic link")
            total += info.file_size
            if (info.file_size > lim.ratio_min_bytes and info.compress_size > 0
                    and info.file_size / info.compress_size > lim.max_compression_ratio):
                raise UnsafeExportError("zip member has a suspicious compression ratio (zip bomb?)")
        if total > lim.max_uncompressed_bytes:
            raise UnsafeExportError("zip uncompressed size exceeds the limit")

        files = [i for i in infos if not i.is_dir() and not i.filename.startswith("__MACOSX/")]
        self.files_seen = [i.filename for i in files]

        def depth_ok(name: str) -> bool:
            return name.count("/") <= 1  # root or one top-level folder

        convs: list[_Member] = []
        manifest: zipfile.ZipInfo | None = None
        assets: zipfile.ZipInfo | None = None
        for info in files:
            base = PurePosixPath(info.filename).name
            if not depth_ok(info.filename):
                continue
            m = CONVERSATION_FILE_RE.match(base)
            if m:
                if info.flag_bits & 0x1:
                    raise ExportError("conversations file is encrypted")
                if info.file_size > lim.max_conversation_file_bytes:
                    raise UnsafeExportError(f"{base} exceeds the size limit")
                convs.append(_Member(info.filename, int(m.group(1)) if m.group(1) else None, info.file_size,
                                     lambda i=info: zf.open(i)))
            elif base == "export_manifest.json":
                manifest = info
            elif base == "conversation_asset_file_names.json":
                assets = info
            elif (ids := _asset_id_from_filename(base)) is not None:
                self.asset_names.setdefault(ids[0], ids[1])
        if not convs:
            raise ExportError("no conversations.json / conversations-NNN.json found in the zip")
        folders = {PurePosixPath(c.name).parent.as_posix() for c in convs}
        if len(folders) > 1:
            self.warnings.append(f"conversation files found in {len(folders)} folders; reading all of them")
        convs.sort(key=lambda c: (-1 if c.index is None else c.index, c.name))
        self._members = convs

        split = sorted({c.index for c in convs if c.index is not None})
        if split:
            if any(c.index is None for c in convs):
                self.warnings.append("both conversations.json and split conversations-N.json files present")
            expected = list(range(split[0], split[0] + len(split)))
            if split[0] != 0 or split != expected:
                self.completeness_issues.append("split conversation files are not numbered contiguously from 0")

        if assets is not None:
            try:
                data = _load_small_json(zf.open(assets), lim.max_aux_json_bytes, "conversation_asset_file_names.json")
                self.asset_names.update(_asset_names_from_json(data))
            except ExportError as e:
                if isinstance(e, UnsafeExportError):
                    raise
                self.warnings.append(str(e))
        if manifest is not None:
            self._check_manifest(zf, manifest, {PurePosixPath(c.name).name for c in convs})

    def _check_manifest(self, zf: zipfile.ZipFile, info: zipfile.ZipInfo, conv_names: set[str]) -> None:
        try:
            data = _load_small_json(zf.open(info), self.limits.max_aux_json_bytes, "export_manifest.json")
        except UnsafeExportError:
            raise
        except ExportError as e:
            self.warnings.append(str(e))
            return
        entries = data.get("export_files") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            self.warnings.append("export_manifest.json has no export_files list")
            return
        self.manifest_files = len(entries)
        listed = {
            PurePosixPath(str(e.get("path", "")).replace("\\", "/")).name
            for e in entries if isinstance(e, dict)
        }
        missing = sorted(n for n in listed if CONVERSATION_FILE_RE.match(n) and n not in conv_names)
        if missing:
            self.completeness_issues.append(
                f"export_manifest.json lists {len(missing)} conversation file(s) missing from the zip")

    # -- streaming ----------------------------------------------------------
    def _raw_items(self, progress: Progress, lo: float, hi: float, label: str) -> Iterator[Any]:
        """Yield every raw conversation object of every member, in file order (one full read of the export)."""
        total_bytes = sum(m.size for m in self._members) or 1
        done_bytes = 0
        lim = self.limits
        n = 0
        for member in self._members:
            text, counter = _open_text(member.opener(), lim.max_conversation_file_bytes, member.name)
            with text:
                try:
                    first = _peek_nonspace(text)
                    items: Iterable[Any]
                    if first == "{":
                        data = json.loads("{" + text.read())
                        if isinstance(data, dict) and isinstance(data.get("conversations"), list):
                            items = data["conversations"]
                        else:
                            items = [data]
                    elif first == "[":
                        items = iter_json_array(_PrefixedText("[", text), chunk_chars=lim.read_chunk_bytes,
                                                max_item_chars=lim.max_conversation_bytes)
                    else:
                        raise ExportError(f"{PurePosixPath(member.name).name}: not a JSON array of conversations")
                    for raw in items:
                        n += 1
                        _safe_progress(progress, lo + (hi - lo) * (done_bytes + counter.consumed) / total_bytes,
                                       f"{label} {n} conversations")
                        yield raw
                except json.JSONDecodeError as e:
                    raise ExportError(f"{PurePosixPath(member.name).name}: malformed JSON ({e.msg})") from None
                except RecursionError:
                    raise UnsafeExportError("JSON nesting too deep") from None
                except UnicodeDecodeError:
                    raise ExportError(f"{PurePosixPath(member.name).name}: not UTF-8") from None
            done_bytes += member.size

    def _prescan(self, progress: Progress) -> dict[str, int]:
        """First pass: validate the whole export and pick, per conversation id, the copy to keep.

        Returns `{conversation id: ordinal of the newest copy}` (ties keep the first copy). Nothing is parsed
        beyond the id and the update time, and nothing is written, so a malformed or oversized export fails here
        before the database is touched.
        """
        best: dict[str, tuple[float, int]] = {}
        for ordinal, raw in enumerate(self._raw_items(progress, 0.0, PRESCAN_SHARE, "checked")):
            self._total += 1
            if self._total > self.limits.max_conversations:
                raise UnsafeExportError("export has too many conversations")
            cid = _raw_conversation_id(raw)
            if cid is None:
                continue
            ts = _raw_update_epoch(raw)
            prev = best.get(cid)
            if prev is None:
                best[cid] = (ts, ordinal)
                continue
            self.duplicates += 1
            if ts > prev[0]:
                best[cid] = (ts, ordinal)
        return {cid: ordinal for cid, (_, ordinal) in best.items()}

    def iter_conversations(self, progress: Progress = None) -> Iterator[ParsedConversation]:
        """Yield parsed conversations, one per id: the newest copy when an id appears more than once.

        Reads the export twice: a validating pre-scan picks the newest copy of every id, then the second pass
        parses and yields only those copies, so an older duplicate is never handed to the caller.
        """
        winners = self._prescan(progress)
        ordinal = -1
        for ordinal, raw in enumerate(self._raw_items(progress, PRESCAN_SHARE, 1.0, "parsed")):
            cid = _raw_conversation_id(raw)
            if cid is not None and winners.get(cid) != ordinal:
                continue  # an older (or equally old, later) copy of a duplicated id
            conv = parse_conversation(raw, asset_names=self.asset_names, stats=self.stats)
            if conv is None:
                self.completeness_issues.append("a conversation record without an id was skipped")
                continue
            if conv.project_id:
                self._projects[conv.project_id] = self._projects.get(conv.project_id, 0) + 1
            yield conv
        if ordinal + 1 != self._total:
            raise ExportError("the export file changed while it was being read")
        if self.duplicates:
            self.warnings.append(f"{self.duplicates} duplicate conversation id(s) in the export (newest kept)")
        for ctype, n in sorted(self.stats.unknown_content_types.items()):
            self.warnings.append(f"unknown content type '{ctype}' in {n} message(s); text extracted best-effort")
        if self.completeness_issues:
            self.warnings.extend(f"export may be incomplete: {i}" for i in dict.fromkeys(self.completeness_issues))

    def projects(self) -> list[ParsedProject]:
        return [
            ParsedProject(id=pid, name=None, sharing_status=SharingStatus.UNKNOWN,
                          metadata={"conversation_count": n, "gizmo_type": "snorlax"})
            for pid, n in sorted(self._projects.items())
        ]


class _PrefixedText(io.TextIOBase):
    """Re-attach characters consumed by `_peek_nonspace` in front of a text stream."""

    def __init__(self, prefix: str, inner: IO[str]):
        self._prefix = prefix
        self._inner = inner

    def readable(self) -> bool:
        return True

    def read(self, size: int | None = -1) -> str:
        if self._prefix:
            p, self._prefix = self._prefix, ""
            if size is None or size < 0:
                return p + self._inner.read()
            return p + self._inner.read(max(0, size - len(p)))
        return self._inner.read(-1 if size is None else size)


def _peek_nonspace(text: IO[str]) -> str | None:
    while True:
        ch = text.read(1)
        if not ch:
            return None
        if ch not in " \t\r\n":
            return ch


def parse_export(path: Path, *, limits: ImportLimits = DEFAULT_LIMITS) -> ParsedExport:
    """Parse a `.zip` export or a bare `conversations.json` / `conversations-NNN.json` into memory."""
    path = Path(path)
    sha = _sha256_file(path)
    with ExportReader(path, limits) as reader:
        convs: dict[str, ParsedConversation] = {}
        for conv in reader.iter_conversations():
            convs[conv.id] = conv
        return ParsedExport(
            source_name=path.name,
            source_sha256=sha,
            conversations=list(convs.values()),
            projects=reader.projects(),
            files_seen=reader.files_seen,
            missing_fields=reader.missing_fields,
            warnings=reader.warnings,
        )


# --------------------------------------------------------------------------- importing into the DB


_TRACKED = ("title", "content_hash", "current_project_id", "membership_known", "is_archived")

# Sources whose membership statements are remote evidence. `user` (typed locally) and `applied` (our own write)
# never are: they must not verify a plan item or be repeated into a snapshot as if the source had said them.
REMOTE_MEMBERSHIP_SOURCES = frozenset({"export", "provider"})
PROVIDER_SOURCE_NAME = "ChatGPT live sync"


def _upsert_conversation(c: Any, conv: ParsedConversation, chash: str, now: str,
                         source: str = "export") -> tuple[str, bool, dict[str, Any]]:
    """Insert or update one conversation and its messages. Returns (status, membership_changed, old)."""
    row = c.execute(
        "SELECT title, content_hash, current_project_id, membership_known, membership_source, is_archived, "
        "branch_count, active_leaf_id, metadata FROM conversations WHERE id = ?", (conv.id,)
    ).fetchone()
    if conv.membership_known:
        project, known = conv.project_id, 1
    elif row is not None:  # source silent: keep what we knew (user-provided / applied)
        project, known, source = row["current_project_id"], row["membership_known"], row["membership_source"]
    else:
        project, known, source = None, 0, "unknown"
    active = [m for m in conv.messages if m.on_active_branch]
    archived = None if conv.is_archived is None else int(conv.is_archived)
    values = {
        "title": conv.title, "content_hash": chash, "current_project_id": project, "membership_known": known,
        "is_archived": archived,
    }
    old_meta = loads(row["metadata"], {}) if row is not None else {}
    meta = {**{k: v for k, v in old_meta.items() if k not in conv.metadata and k != "attachments"},
            **conv.metadata}
    if row is None:
        c.execute(
            "INSERT INTO conversations (id, title, current_project_id, membership_known, membership_source, "
            "content_hash, is_archived, default_model, message_count, user_message_count, branch_count, "
            "active_leaf_id, created_at, updated_at, first_seen_at, last_seen_at, missing_in_source, metadata) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)",
            (conv.id, conv.title, project, known, source, chash, archived, conv.default_model, len(active),
             sum(1 for m in active if m.role == "user"), conv.branch_count, conv.active_leaf_id, conv.created_at,
             conv.updated_at, now, now, dumps(meta)),
        )
        _insert_messages(c, conv)
        return "new", False, {}
    old = {k: row[k] for k in _TRACKED}
    changed = any(old[k] != values[k] for k in _TRACKED)
    membership_changed = (old["current_project_id"], old["membership_known"]) != (project, known)
    restructure = (row["content_hash"] != chash or row["active_leaf_id"] != conv.active_leaf_id
                   or row["branch_count"] != conv.branch_count)
    c.execute(
        "UPDATE conversations SET title = ?, current_project_id = ?, membership_known = ?, membership_source = ?, "
        "content_hash = ?, is_archived = ?, default_model = ?, message_count = ?, user_message_count = ?, "
        "branch_count = ?, active_leaf_id = ?, created_at = COALESCE(?, created_at), "
        "updated_at = COALESCE(?, updated_at), last_seen_at = ?, missing_in_source = 0, metadata = ? WHERE id = ?",
        (conv.title, project, known, source, chash, archived, conv.default_model, len(active),
         sum(1 for m in active if m.role == "user"), conv.branch_count, conv.active_leaf_id, conv.created_at,
         conv.updated_at, now, dumps(meta), conv.id),
    )
    if restructure:
        c.execute("DELETE FROM messages WHERE conversation_id = ?", (conv.id,))
        _insert_messages(c, conv)
    return ("changed" if changed or restructure else "unchanged"), membership_changed, old


def _insert_messages(c: Any, conv: ParsedConversation) -> None:
    c.executemany(
        "INSERT INTO messages (id, conversation_id, parent_id, role, author_name, content_type, text, created_at, "
        "position, on_active_branch, weight, metadata) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (m.id, conv.id, m.parent_id, m.role, m.author_name, m.content_type, m.text, m.created_at,
             m.position if m.on_active_branch else None, int(m.on_active_branch), ROLE_WEIGHTS.get(m.role, 1.0),
             dumps(m.metadata) if m.metadata else None)
            for m in conv.messages
        ],
    )


class ImportBusy(RuntimeError):
    """Another import or inbox sync holds the import lock (a server job, or the CLI in another process)."""


@dataclass
class _HeldLock:
    handle: IO[str] | None
    owner: int
    depth: int


_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[str, _HeldLock] = {}
INTERRUPTED_IMPORT = "interrupted: the process stopped before the import finished"


def _lock_file(db: Database) -> str | None:
    return None if db.path == ":memory:" else f"{db.path}.import-lock"


@contextmanager
def import_lock(db: Database) -> Iterator[None]:
    """Hold the import lock: at most one import / inbox sync per database, across threads and processes.

    Cross-process exclusion uses `flock` on a file next to the database, so the kernel releases it when the
    holder dies (no stale lease to expire). Re-entrant within one thread (a sync holds it around its imports).
    Raises `ImportBusy` at once when someone else holds it.
    """
    key = _lock_file(db) or f"memory:{id(db)}"
    me = threading.get_ident()
    with _LOCKS_GUARD:
        held = _LOCKS.get(key)
        if held is not None:
            if held.owner != me:
                raise ImportBusy("another import or sync is already running; try again when it has finished")
            held.depth += 1
        else:
            handle: IO[str] | None = None
            path = _lock_file(db)
            if path is not None and fcntl is not None:
                handle = open(path, "a+", encoding="utf-8")  # noqa: SIM115 - closed on release
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    handle.close()
                    raise ImportBusy("another import or sync is already running (perhaps the CLI or the server); "
                                     "try again when it has finished") from None
            held = _HeldLock(handle, me, 1)
            _LOCKS[key] = held
    try:
        yield
    finally:
        with _LOCKS_GUARD:
            held.depth -= 1
            if held.depth == 0:
                _LOCKS.pop(key, None)
                if held.handle is not None:
                    try:
                        if fcntl is not None:
                            fcntl.flock(held.handle.fileno(), fcntl.LOCK_UN)
                    finally:
                        held.handle.close()


def recover_interrupted_imports(db: Database) -> int:
    """Mark `imports` rows left `running` by a process that died as failed. Returns how many.

    Only runs when the import lock is free: a row is `running` for real only while its importer holds the lock.
    """
    try:
        with import_lock(db), db.tx() as c:
            return c.execute("UPDATE imports SET status = 'failed', error = COALESCE(error, ?) "
                             "WHERE status = 'running'", (INTERRUPTED_IMPORT,)).rowcount
    except ImportBusy:
        return 0


def import_export(
    db: Database,
    path: str | Path,
    *,
    actor: str,
    progress: Progress = None,
    limits: ImportLimits = DEFAULT_LIMITS,
    assume_complete: bool | None = None,
    source_name: str | None = None,
) -> ImportResult:
    """Import an export and take an immutable snapshot.

    - `source_name` is the user's name for the file (an upload is stored under a generated name); it is recorded
      on the import and decides whether a bare JSON file counts as the whole export (`conversations.json`).
    - The whole export is validated first (a pre-scan); a malformed or oversized export fails before anything
      is written. Conversations are then written in short batched transactions, so job progress is visible and
      other writers are not blocked for the whole import. Missing-marking, the snapshot and the `succeeded`
      status are written together in one final transaction.
    - Conversations are deduplicated by stable id (the newest copy in the export wins); unchanged ones only get
      `last_seen_at` bumped. Changed ones get fresh messages and content hash (`analyzed_hash` no longer matches).
    - A conversation whose stored copy is newer than the export's copy is left as it is (`conversations_stale`):
      an older export never rolls back newer data.
    - Conversations absent from the export are flagged `missing_in_source = 1` (never deleted), only when the
      export looks complete, and never when a stored conversation was updated after the export's newest
      conversation (the export is then older than data already imported). `assume_complete=True` is the
      caller's word that this is the whole, current export and overrides both checks.
    - Only one import runs at a time (`ImportBusy` otherwise, also across processes).
    - Raises `ExportError` / `UnsafeExportError`; the `imports` row is then marked failed, no snapshot is taken
      and nothing is marked missing.
    """
    path = Path(path)
    if not path.is_file():
        raise ExportError(f"export file not found: {path.name}")
    shown = PurePosixPath((source_name or "").replace("\\", "/")).name or path.name
    with import_lock(db):
        recover_interrupted_imports(db)  # we hold the lock: any row still 'running' belongs to a dead process
        import_id = new_id("imp")
        sha = _sha256_file(path)
        started = utcnow()
        with db.tx() as c:
            c.execute("INSERT INTO imports (id, source_name, source_sha256, imported_at, status) VALUES (?,?,?,?,?)",
                      (import_id, shown, sha, started, "running"))
        _safe_progress(progress, 0.0, "reading export")
        try:
            result = _run_import(db, path, import_id, sha, actor=actor, progress=progress, limits=limits,
                                 assume_complete=assume_complete, source_name=shown)
        except BaseException as e:
            msg = str(e) if isinstance(e, ExportError) else f"{type(e).__name__}: import failed"
            with db.tx() as c:
                c.execute("UPDATE imports SET status = 'failed', error = ? WHERE id = ?", (msg, import_id))
            db.audit(actor, "import.failed", "import", import_id, {"source_name": shown, "error": msg})
            raise
    _safe_progress(progress, 1.0, "import finished")
    return result


def _is_stale(conv: ParsedConversation, stored: Any) -> bool:
    """True when the database already holds a newer copy of this conversation than the export does."""
    if stored is None:
        return False
    new, old = _epoch(conv.updated_at), _epoch(stored["updated_at"])
    return new is not None and old is not None and new < old


class _ImportRun:
    """State of one import (export or provider): what was seen, counted and must go into the snapshot."""

    def __init__(self, db: Database, now: str, *, source: str = "export"):
        self.db = db
        self.now = now
        self.source = source
        self.counts: Counter[str] = Counter()
        self.status_by_id: dict[str, str] = {}
        self.snap_rows: dict[str, SnapshotRow] = {}
        self.projects_seen: set[str] = set()
        self.membership_events: list[dict[str, Any]] = []
        self.export_newest: float | None = None
        # Provider runs: rows of the snapshot before this run, i.e. the last membership the source stated.
        self.prev_rows: dict[str, SnapshotRow] = {}
        self.observed_at = now  # provider runs: when the source was read (stored with provider names)

    def mark(self, cid: str | None) -> tuple[Any, ...]:
        """The in-memory state one object's write may change (`restore` undoes it with its savepoint)."""
        return (cid, cid in self.status_by_id, self.status_by_id.get(cid or ""), self.snap_rows.get(cid or ""),
                Counter(self.counts), set(self.projects_seen), len(self.membership_events), self.export_newest)

    def restore(self, mark: tuple[Any, ...]) -> None:
        cid, had, status, snap, counts, projects, events, newest = mark
        if cid is not None:
            self.status_by_id.pop(cid, None)
            self.snap_rows.pop(cid, None)
            if had:
                self.status_by_id[cid] = status
            if snap is not None:
                self.snap_rows[cid] = snap
        self.counts, self.projects_seen, self.export_newest = counts, projects, newest
        del self.membership_events[events:]

    def write_batch(self, batch: list[ParsedConversation]) -> None:
        if not batch:
            return
        with self.db.tx() as c:
            for conv in batch:
                self._write_one(c, conv)
        batch.clear()

    def _ensure_project(self, c: Any, project_id: str) -> None:
        if project_id in self.projects_seen:
            return
        self.projects_seen.add(project_id)
        exists = c.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone()
        upsert_project(self.db, project_id, None, source=self.source)
        if exists is None:
            self.counts["projects_new"] += 1

    def _repeat_stored(self, cid: str, stored: Any) -> SnapshotRow:
        """A snapshot row that repeats earlier evidence without claiming this run observed it.

        Membership comes from the previous snapshot (provider runs) or from the stored row when a remote source
        stated it, never from a local override (`user`, `applied`).
        """
        prev = self.prev_rows.get(cid) if self.source == "provider" else None
        if prev is not None:
            return SnapshotRow(cid, stored["content_hash"], prev.project_id, prev.membership_known,
                               stored["updated_at"], False)
        known = bool(stored["membership_known"]) and stored["membership_source"] in REMOTE_MEMBERSHIP_SOURCES
        return SnapshotRow(cid, stored["content_hash"], stored["current_project_id"] if known else None, known,
                           stored["updated_at"], False)

    def _write_one(self, c: Any, conv: ParsedConversation, *, observed: bool = True) -> None:
        ts = _epoch(conv.updated_at)
        if ts is not None and (self.export_newest is None or ts > self.export_newest):
            self.export_newest = ts
        stored = c.execute("SELECT updated_at, content_hash, current_project_id, membership_known, "
                           "membership_source FROM conversations WHERE id = ?", (conv.id,)).fetchone()
        if _is_stale(conv, stored):
            # An older copy than the one stored: keep the stored row (content, membership, missing flag, times).
            # The snapshot repeats the stored state, unobserved, so the newest snapshot never shows a rolled-back
            # membership, and a stale copy never verifies a plan item.
            self.status_by_id[conv.id] = "stale"
            self.snap_rows[conv.id] = self._repeat_stored(conv.id, stored)
            return
        if conv.project_id:
            self._ensure_project(c, conv.project_id)
        chash = active_hash(conv)
        status, membership_changed, old = _upsert_conversation(c, conv, chash, self.now, self.source)
        self.status_by_id[conv.id] = status
        if membership_changed and status != "new":
            self.counts["membership_changed"] += 1
            self.membership_events.append({"conversation_id": conv.id, "from": old.get("current_project_id"),
                                           "to": conv.project_id})
        self.counts["messages_imported"] += len(conv.messages) if status != "unchanged" else 0
        if conv.membership_known:
            row = SnapshotRow(conv.id, chash, conv.project_id, True, conv.updated_at, observed)
        elif self.source == "provider" and stored is not None:
            row = self._repeat_stored(conv.id, stored)._replace(content_hash=chash, update_time=conv.updated_at)
        else:
            row = SnapshotRow(conv.id, chash, None, False, conv.updated_at, observed)
        self.snap_rows[conv.id] = row

    def observe_listed(self, c: Any, cid: str, membership: tuple[bool, str | None], *, observed: bool,
                       archived: bool | None) -> bool:
        """A conversation listed in this run whose body was not refetched (unchanged). False when unknown here.

        It counts as seen (`last_seen_at`, missing flag cleared) without rewriting its messages. A fresh membership
        statement is applied (a move alone is a change); without one the stored remote membership is repeated.
        """
        row = c.execute("SELECT content_hash, current_project_id, membership_known, membership_source, updated_at, "
                        "is_archived FROM conversations WHERE id = ?", (cid,)).fetchone()
        if row is None:
            return False
        sets: dict[str, Any] = {"last_seen_at": self.now, "missing_in_source": 0}
        status = "unchanged"
        known, project = membership
        if known:
            if project:
                self._ensure_project(c, project)
            sets.update(current_project_id=project, membership_known=1, membership_source=self.source)
            if (row["current_project_id"], row["membership_known"]) != (project, 1):
                status = "changed"
                self.counts["membership_changed"] += 1
                self.membership_events.append({"conversation_id": cid, "from": row["current_project_id"],
                                               "to": project})
            snap = SnapshotRow(cid, row["content_hash"], project, True, row["updated_at"], observed)
        else:
            snap = self._repeat_stored(cid, row)
        if archived is not None and row["is_archived"] != int(archived):
            sets["is_archived"] = int(archived)
            status = "changed"
        c.execute(f"UPDATE conversations SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?",  # noqa: S608
                  (*sets.values(), cid))
        self.status_by_id[cid] = status
        self.snap_rows[cid] = snap
        return True

    def carry_unseen(self, c: Any) -> None:
        """Partial provider snapshot: repeat every present conversation this run did not observe."""
        for r in c.execute("SELECT id, content_hash, current_project_id, membership_known, membership_source, "
                           "updated_at FROM conversations WHERE missing_in_source = 0").fetchall():
            if r["id"] in self.status_by_id:
                continue
            self.snap_rows[r["id"]] = self._repeat_stored(r["id"], r)
            self.counts["conversations_carried"] += 1


def _finalize_import(
    c: Any, run: _ImportRun, import_id: str, *, label: str, complete: bool, assume_complete: bool | None,
    previously_present: int, warnings: list[str], missing_fields: dict[str, int], extra_stats: dict[str, Any],
    content_stats: dict[str, Any], sync_state: tuple[str, str | None, dict[str, Any]] | None, actor: str,
    audit_details: dict[str, Any], carry_unseen: bool,
) -> tuple[str, ImportStats, list[str]]:
    """Shared last step of every import (caller holds the import lock and the open transaction `c`).

    Shrink heuristic, absent / protected conversations, missing-marking (complete sources only), carry-forward
    (partial provider runs), the snapshot, the `imports` row, `sync_state` and the audit trail.
    Returns (snapshot id, stats, warnings).
    """
    db = run.db
    status_by_id = run.status_by_id
    stale = sum(1 for v in status_by_id.values() if v == "stale")
    if complete and previously_present >= 20 and len(status_by_id) < 0.5 * previously_present:
        complete = False
        warnings.append(f"{label} has {len(status_by_id)} conversations but {previously_present} were present "
                        "before; treating it as partial")
    if assume_complete is not None:
        complete = assume_complete

    absent: list[str] = []
    protected: list[str] = []
    for r in c.execute("SELECT id, updated_at, created_at FROM conversations WHERE missing_in_source = 0").fetchall():
        if r["id"] in status_by_id:
            continue
        absent.append(r["id"])
        newest = max((t for t in (_epoch(r["updated_at"]), _epoch(r["created_at"])) if t is not None), default=None)
        if run.export_newest is not None and newest is not None and newest > run.export_newest:
            protected.append(r["id"])  # it existed after this export was taken: absence proves nothing
    if assume_complete is True:
        protected = []  # the caller vouches that this is the whole, current export
    elif stale or protected:
        warnings.append(
            f"this {label} is older than data already imported ({stale} conversation(s) have a newer stored "
            f"copy, kept as is; {len(protected)} absent conversation(s) were updated after the {label}'s "
            "newest conversation, not marked missing)")
        complete = False
    to_mark = absent if complete else []
    if to_mark:
        c.executemany("UPDATE conversations SET missing_in_source = 1 WHERE id = ?", [(a,) for a in to_mark])
    elif absent and not complete:
        if carry_unseen:
            warnings.append(f"{len(absent)} known conversation(s) not observed in this {label}; carried forward "
                            "unchanged, not marked missing (coverage is not verified)")
        else:
            warnings.append(f"{len(absent)} known conversation(s) absent from this {label}; not marked "
                            f"missing because the {label} may be partial")
    if carry_unseen and not complete:
        run.carry_unseen(c)

    snapshot_id = create_snapshot(db, import_id, source=run.source, is_complete=complete,
                                  rows=list(run.snap_rows.values()))
    by_status = Counter(status_by_id.values())
    stats: ImportStats = {
        "conversations_new": by_status["new"],
        "conversations_changed": by_status["changed"],
        "conversations_unchanged": by_status["unchanged"],
        "conversations_stale": stale,
        # Partial provider runs carry absent rows forward: only what was really marked counts as missing there.
        "conversations_missing": len(to_mark) if carry_unseen else len(absent),
        "missing_protected": len(protected),
        "projects_new": run.counts["projects_new"],
        "projects_total": len(run.projects_seen),
        "conversations_in_export": len(status_by_id),
        "membership_changed": run.counts["membership_changed"],
        "missing_marked": bool(to_mark),
        "export_complete": complete,
        **extra_stats,  # type: ignore[typeddict-item]
        "messages_imported": run.counts["messages_imported"],
        "content": content_stats,
    }
    if carry_unseen:
        stats["conversations_carried"] = run.counts["conversations_carried"]
        stats["conversations_unobserved"] = len(absent)
    warnings = list(dict.fromkeys(warnings))
    c.execute(
        "UPDATE imports SET status = 'succeeded', snapshot_id = ?, stats = ?, missing_fields = ?, error = NULL "
        "WHERE id = ?",
        (snapshot_id, dumps(stats), dumps(missing_fields), import_id),
    )
    if sync_state is not None:
        state_id, cursor, details = sync_state
        c.execute(
            "INSERT INTO sync_state (id, last_sync_at, cursor, status, details) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET last_sync_at = excluded.last_sync_at, cursor = excluded.cursor, "
            "status = excluded.status, details = excluded.details",
            (state_id, run.now, cursor, "complete" if complete else "partial",
             dumps({"snapshot_id": snapshot_id, **details})),
        )
    for ev in run.membership_events:
        db.audit(actor, "conversation.membership_changed_in_source", "conversation", ev["conversation_id"],
                 {"from": ev["from"], "to": ev["to"], "import_id": import_id})
    db.audit(actor, "import.completed", "import", import_id, {
        **audit_details, "snapshot_id": snapshot_id,
        "stats": {k: v for k, v in stats.items() if k != "content"}, "missing_fields": missing_fields,
        "warnings": len(warnings),
    })
    return snapshot_id, stats, warnings


def _run_import(
    db: Database, path: Path, import_id: str, sha: str, *, actor: str, progress: Progress, limits: ImportLimits,
    assume_complete: bool | None, source_name: str,
) -> ImportResult:
    run = _ImportRun(db, utcnow())
    with ExportReader(path, limits, display_name=source_name) as reader:
        previously_present = db.scalar("SELECT COUNT(*) FROM conversations WHERE missing_in_source = 0") or 0
        batch: list[ParsedConversation] = []
        batch_messages = 0
        for conv in reader.iter_conversations(
                progress=(lambda f, m: _safe_progress(progress, 0.9 * f, m)) if progress else None):
            batch.append(conv)
            batch_messages += len(conv.messages)
            if len(batch) >= IMPORT_BATCH_CONVERSATIONS or batch_messages >= IMPORT_BATCH_MESSAGES:
                run.write_batch(batch)
                batch_messages = 0
        run.write_batch(batch)
        with db.tx() as c:
            missing_fields = reader.missing_fields
            snapshot_id, stats, warnings = _finalize_import(
                c, run, import_id, label="export", complete=reader.complete, assume_complete=assume_complete,
                previously_present=previously_present, warnings=reader.warnings, missing_fields=missing_fields,
                extra_stats={"duplicates": reader.duplicates}, content_stats=reader.stats.as_dict(),
                sync_state=("export", import_id, {"source_sha256": sha, "files": len(reader.files_seen)}),
                actor=actor, audit_details={"source_name": source_name, "source_sha256": sha}, carry_unseen=False)
    return {"import_id": import_id, "snapshot_id": snapshot_id, "stats": stats, "warnings": warnings,
            "missing_fields": missing_fields}


# --------------------------------------------------------------------------- provider (live sync) import


class StaleBaseline(ImportBusy):
    """Another import published a snapshot while a live sync was fetching: its baseline is stale."""


@dataclass(frozen=True)
class ProviderProject:
    """A project as a provider listing stated it. `None` = not stated (never "clear this value")."""

    id: str
    name: str | None = None
    instructions: str | None = None


@dataclass
class ProviderBatch:
    """Validated observations of one live sync run, ready for `import_conversations`.

    - `details`: full conversation objects (id and mapping already validated by the reader).
    - `seen`: every conversation id listed in this run (details included).
    - `membership`: fresh membership statements (`None` = in no project); absent = the run has no fresh fact.
    - `unverifiable`: observed conversations whose membership evidence conflicted: their snapshot rows are not
      `observed`, so they can never verify a plan item.
    - `archived`: `is_archived` from listings; `live_meta`: per fetched detail, stored as `metadata.live`.
    """

    run_id: str
    details: list[dict[str, Any]] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    membership: dict[str, str | None] = field(default_factory=dict)
    unverifiable: set[str] = field(default_factory=set)
    archived: dict[str, bool] = field(default_factory=dict)
    live_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    projects: list[ProviderProject] = field(default_factory=list)
    complete: bool = False
    warnings: list[str] = field(default_factory=list)
    observed_at: str | None = None  # when the run started reading (the age of its provider names)


def import_conversations(db: Database, batch: ProviderBatch, *, actor: str,
                         expected_snapshot_id: str | None) -> ImportResult:
    """Import one provider batch atomically and take a provider snapshot (`source = 'provider'`).

    `expected_snapshot_id` is the newest snapshot when the run started fetching: if another import published a
    snapshot since, `StaleBaseline` is raised and nothing is written. The import row carries the synthetic
    `source_sha256 = live:<run id>`. A partial batch (`complete=False`, always in v1) never marks anything
    missing: unobserved conversations are carried into the snapshot unchanged, so membership never shrinks.
    """
    with import_lock(db):
        recover_interrupted_imports(db)
        latest = db.scalar("SELECT id FROM snapshots ORDER BY created_at DESC, rowid DESC LIMIT 1")
        if latest != expected_snapshot_id:
            raise StaleBaseline("another import finished while the live sync was fetching; its data is now stale")
        import_id = new_id("imp")
        sha = f"live:{batch.run_id}"
        with db.tx() as c:
            c.execute("INSERT INTO imports (id, source_name, source_sha256, imported_at, status) VALUES (?,?,?,?,?)",
                      (import_id, PROVIDER_SOURCE_NAME, sha, utcnow(), "running"))
        try:
            return _run_provider_import(db, batch, import_id, sha, actor=actor)
        except BaseException as e:
            msg = f"{type(e).__name__}: import failed"
            with db.tx() as c:
                c.execute("UPDATE imports SET status = 'failed', error = ? WHERE id = ?", (msg, import_id))
            db.audit(actor, "import.failed", "import", import_id, {"source_name": PROVIDER_SOURCE_NAME, "error": msg})
            raise


@dataclass(frozen=True)
class ProviderEvidence:
    """What one live run established about one conversation.

    `membership`: (fresh statement?, project id or None = in no project). `unverifiable`: conflicting evidence, so its
    snapshot row is not `observed`. `archived`: the listings' `is_archived`. `live_meta`: stored as `metadata.live`.
    """

    membership: tuple[bool, str | None] = (False, None)
    unverifiable: bool = False
    archived: bool | None = None
    live_meta: dict[str, Any] | None = None


def _write_provider_detail(c: Any, run: _ImportRun, obj: dict[str, Any], stats: ParseStats, warnings: list[str],
                           evidence: Callable[[str], ProviderEvidence]) -> str | None:
    """Parse and write one validated provider detail. Its conversation id when the writer accepted it (not skipped,
    not stale), else None."""
    conv = parse_conversation(obj, stats=stats)
    if conv is None:
        warnings.append("a conversation without a usable id was skipped")
        return None
    ev = evidence(conv.id)
    if ev.membership[0]:
        conv.project_id, conv.membership_known = ev.membership[1], True
    elif ev.unverifiable:
        conv.project_id, conv.membership_known = None, False  # conflicting evidence: keep what we knew
    if conv.is_archived is None:
        hint = ev.archived
        if hint is None:
            stored = c.execute("SELECT is_archived FROM conversations WHERE id = ?", (conv.id,)).fetchone()
            hint = None if stored is None or stored["is_archived"] is None else bool(stored["is_archived"])
        conv.is_archived = hint
    if ev.live_meta is not None:
        conv.metadata["live"] = ev.live_meta
    run._write_one(c, conv, observed=not ev.unverifiable)
    return None if run.status_by_id.get(conv.id) == "stale" else conv.id


def _batch_evidence(batch: ProviderBatch) -> Callable[[str], ProviderEvidence]:
    def lookup(cid: str) -> ProviderEvidence:
        return ProviderEvidence((True, batch.membership[cid]) if cid in batch.membership else (False, None),
                                cid in batch.unverifiable, batch.archived.get(cid), batch.live_meta.get(cid))

    return lookup


def _run_provider_import(db: Database, batch: ProviderBatch, import_id: str, sha: str, *,
                         actor: str) -> ImportResult:
    run = _ImportRun(db, utcnow(), source="provider")
    run.observed_at = batch.observed_at or run.now
    latest = db.scalar("SELECT id FROM snapshots ORDER BY created_at DESC, rowid DESC LIMIT 1")
    run.prev_rows = snapshot_rows(db, latest) if latest else {}
    stats = ParseStats()
    warnings = list(batch.warnings)
    evidence = _batch_evidence(batch)
    with db.tx() as c:
        previously_present = c.execute("SELECT COUNT(*) FROM conversations WHERE missing_in_source = 0").fetchone()[0]
        for project in batch.projects:
            _apply_provider_project(c, run, project, actor=actor)
        for obj in batch.details:
            _write_provider_detail(c, run, obj, stats, warnings, evidence)
        for cid in sorted(batch.seen - set(run.status_by_id)):
            ev = evidence(cid)
            if not run.observe_listed(c, cid, ev.membership, observed=not ev.unverifiable, archived=ev.archived):
                run.counts["listed_not_imported"] += 1
        missing_fields = dict(sorted(stats.missing_fields.items()))
        snapshot_id, out_stats, warnings = _finalize_import(
            c, run, import_id, label="live sync run", complete=batch.complete, assume_complete=None,
            previously_present=previously_present, warnings=warnings, missing_fields=missing_fields,
            extra_stats={"listed_not_imported": run.counts["listed_not_imported"],
                         "projects_updated": run.counts["projects_updated"]},
            content_stats=stats.as_dict(), sync_state=None, actor=actor,
            audit_details={"source_name": PROVIDER_SOURCE_NAME, "source_sha256": sha}, carry_unseen=True)
    return {"import_id": import_id, "snapshot_id": snapshot_id, "stats": out_stats, "warnings": warnings,
            "missing_fields": missing_fields}


# What one odd but validated object can raise while it is parsed or written (a lone surrogate, a value of the wrong
# type, an integer too large to bind): that object is skipped, the rest of its batch commits. Anything else (the
# database itself: locked, full, read-only) fails the whole batch.
OBJECT_WRITE_ERRORS: tuple[type[Exception], ...] = (
    ArithmeticError, LookupError, TypeError, ValueError, AttributeError, RecursionError,
    sqlite3.IntegrityError, sqlite3.DataError)


class ProviderWriter:
    """One live sync run's import: one `imports` row, several committed write batches, one final snapshot.

    The caller holds `import_lock` from `open()` through `finalize()` / `fail()` and calls everything from one
    thread. `open()` recovers interrupted imports first (never again during the run: that would fail our own row),
    rejects a stale listing baseline and freezes the previous snapshot's rows. The `imports` row (`running`,
    `source_sha256 = live:<run id>`) is inserted in the first committed batch, together with its data, so a rolled
    back batch leaves no phantom import. Each batch writes details and listed-only observations and audits its
    membership changes in its own transaction; `finalize()` writes the remaining listed fallback, carries every
    unobserved conversation forward (`observed = 0`, never marked missing unless `complete`) and publishes the one
    snapshot. After a failed batch the in-memory state may not match the database: call `fail()`, never `finalize()`.

    Each detail and each project is written under its own savepoint: one that raises an `OBJECT_WRITE_ERRORS` error
    is rolled back alone (database and in-memory state) and listed in `rejected` / `rejected_projects` for that
    flush, so the caller can defer it.
    """

    def __init__(self, db: Database, *, run_id: str, actor: str, observed_at: str | None = None):
        self.db = db
        self.actor = actor
        self.sha = f"live:{run_id}"
        self.observed_at = observed_at
        self.import_id: str | None = None
        self.batches = 0  # committed write batches
        self.imported = 0  # details accepted by committed batches
        self.closed = False
        self.run = _ImportRun(db, utcnow(), source="provider")
        self.stats = ParseStats()
        self.warnings: list[str] = []
        self.previously_present = 0
        self.rejected: list[str] = []  # conversation ids the last flush could not store
        self.rejected_projects: list[str] = []  # project ids the last flush could not store

    def _isolated(self, c: Any, cid: str | None, write: Callable[[], Any]) -> tuple[bool, Any]:
        """(True, result) or, when `write` raised an object error, (False, None) with its effects undone."""
        mark, stats, warnings = self.run.mark(cid), self.stats.copy(), len(self.warnings)
        c.execute("SAVEPOINT live_object")
        try:
            result = write()
        except OBJECT_WRITE_ERRORS as e:
            c.execute("ROLLBACK TO live_object")
            c.execute("RELEASE live_object")
            self.run.restore(mark)
            self.stats = stats
            del self.warnings[warnings:]
            log.warning("live sync skipped an object it could not store", extra={"error_type": type(e).__name__})
            return False, None
        c.execute("RELEASE live_object")
        return True, result

    def open(self, expected_snapshot_id: str | None) -> None:
        recover_interrupted_imports(self.db)
        latest = self.db.scalar("SELECT id FROM snapshots ORDER BY created_at DESC, rowid DESC LIMIT 1")
        if latest != expected_snapshot_id:
            raise StaleBaseline("another import finished while the live sync was listing; its data is now stale")
        self.run = _ImportRun(self.db, utcnow(), source="provider")
        self.run.observed_at = self.observed_at or self.run.now
        self.run.prev_rows = snapshot_rows(self.db, latest) if latest else {}
        self.previously_present = int(self.db.scalar(
            "SELECT COUNT(*) FROM conversations WHERE missing_in_source = 0") or 0)

    def _row(self, c: Any) -> str:
        if self.import_id is not None:
            return self.import_id
        import_id = new_id("imp")
        c.execute("INSERT INTO imports (id, source_name, source_sha256, imported_at, status) VALUES (?,?,?,?,?)",
                  (import_id, PROVIDER_SOURCE_NAME, self.sha, utcnow(), "running"))
        return import_id

    def _observe(self, c: Any, listed: Sequence[tuple[str, ProviderEvidence]]) -> None:
        for cid, ev in listed:
            if cid in self.run.status_by_id:
                continue
            if not self.run.observe_listed(c, cid, ev.membership, observed=not ev.unverifiable,
                                           archived=ev.archived):
                self.run.counts["listed_not_imported"] += 1

    def flush(self, *, details: Sequence[tuple[dict[str, Any], ProviderEvidence]] = (),
              listed: Sequence[tuple[str, ProviderEvidence]] = (), projects: Sequence[ProviderProject] = (),
              publish: Callable[[str, int, int], None] | None = None) -> list[str]:
        """Commit one write batch; returns the ids of the details the writer accepted, once committed.

        Accepted means written: not rejected, not skipped as unusable and not older than the stored copy. The
        list is returned only after the transaction commits (a failed batch raises instead).
        `publish(import_id, imported_total, batches_total)` runs inside the batch transaction (progress counters
        commit atomically with the data).
        """
        if self.closed:
            raise RuntimeError("the live import is already closed")
        by_id = {obj.get("conversation_id", obj.get("id")): ev for obj, ev in details}
        accepted: list[str] = []
        rejected: list[str] = []
        rejected_projects: list[str] = []
        with self.db.tx() as c:
            import_id = self._row(c)
            for project in projects:
                ok, _ = self._isolated(c, None, lambda p=project: _apply_provider_project(c, self.run, p,
                                                                                      actor=self.actor))
                if not ok:
                    rejected_projects.append(project.id)
            for obj, _ev in details:
                cid = obj.get("conversation_id", obj.get("id"))
                ok, written = self._isolated(c, cid, lambda o=obj: _write_provider_detail(
                    c, self.run, o, self.stats, self.warnings, lambda i: by_id.get(i, ProviderEvidence())))
                if not ok:
                    rejected.append(cid)
                elif written is not None and written not in accepted:
                    accepted.append(written)
            self._observe(c, listed)
            for ev in self.run.membership_events:
                self.db.audit(self.actor, "conversation.membership_changed_in_source", "conversation",
                              ev["conversation_id"], {"from": ev["from"], "to": ev["to"], "import_id": import_id})
            self.run.membership_events.clear()
            if publish is not None:
                publish(import_id, self.imported + len(accepted), self.batches + 1)
        self.import_id = import_id
        self.batches += 1
        self.imported += len(accepted)
        self.rejected, self.rejected_projects = rejected, rejected_projects
        return accepted

    def finalize(self, *, listed: Sequence[tuple[str, ProviderEvidence]] = (), warnings: Sequence[str] = (),
                 complete: bool = False) -> ImportResult:
        """The listed fallback, carry-forward, the one snapshot, `succeeded` and `import.completed`, in one tx."""
        if self.closed:
            raise RuntimeError("the live import is already closed")
        with self.db.tx() as c:
            import_id = self._row(c)
            self._observe(c, listed)
            missing_fields = dict(sorted(self.stats.missing_fields.items()))
            snapshot_id, out_stats, out_warnings = _finalize_import(
                c, self.run, import_id, label="live sync run", complete=complete, assume_complete=None,
                previously_present=self.previously_present, warnings=[*self.warnings, *warnings],
                missing_fields=missing_fields,
                extra_stats={"listed_not_imported": self.run.counts["listed_not_imported"],
                             "projects_updated": self.run.counts["projects_updated"],
                             "write_batches": self.batches},
                content_stats=self.stats.as_dict(), sync_state=None, actor=self.actor,
                audit_details={"source_name": PROVIDER_SOURCE_NAME, "source_sha256": self.sha}, carry_unseen=True)
        self.import_id = import_id
        self.closed = True
        return {"import_id": import_id, "snapshot_id": snapshot_id, "stats": out_stats, "warnings": out_warnings,
                "missing_fields": missing_fields}

    def fail(self, error: BaseException) -> None:
        """Mark our row failed (fixed message; committed batches stay). Nothing to do before the first batch."""
        self.closed = True
        if self.import_id is None:
            return
        msg = f"{type(error).__name__}: import failed"
        with self.db.tx() as c:
            c.execute("UPDATE imports SET status = 'failed', error = ? WHERE id = ?", (msg, self.import_id))
        self.db.audit(self.actor, "import.failed", "import", self.import_id,
                      {"source_name": PROVIDER_SOURCE_NAME, "error": msg})


def alias_key(name: str) -> str:
    """Comparison key for project names: Unicode-normalised, case-folded, whitespace-collapsed."""
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def _clean_project_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    name = " ".join(value.split())
    return name if 0 < len(name) <= 200 else None


def _name_user_owned(row: Any, meta: dict[str, Any]) -> bool:
    """A known name is the user's unless it provably came from a provider or a URL slug (legacy: the user's)."""
    return bool(row["name_known"]) and meta.get("name_source") not in ("provider", "url_slug")


def _apply_provider_project(c: Any, run: _ImportRun, project: ProviderProject, *, actor: str) -> None:
    """Record a provider-stated project name / instructions with user provenance precedence.

    Provider names replace placeholders and URL-slug names and update earlier provider names (the old provider
    name is kept as an alias). A name the user supplied always wins locally; a distinct provider spelling is kept
    as an alias (not when it differs only by Unicode normalisation, case or whitespace). Provider instructions
    fill or refresh provider-owned instructions and never overwrite the user's; an omitted field never clears.
    Sharing stays as it is. Projects are matched by id only and never deactivated.
    """
    db, now = run.db, run.now
    name = _clean_project_name(project.name)
    instructions = project.instructions if isinstance(project.instructions, str) and project.instructions.strip() \
        else None
    run.projects_seen.add(project.id)
    row = c.execute("SELECT * FROM projects WHERE id = ?", (project.id,)).fetchone()
    if row is None:
        upsert_project(db, project.id, name, instructions=instructions, source="provider")
        meta = {"name_source": "provider" if name else None, "provider_name": name,
                "name_updated_at": now if name else None,
                "provider_name_observed_at": run.observed_at if name else None,
                "instructions_source": "provider" if instructions is not None else None}
        c.execute("UPDATE projects SET metadata = ? WHERE id = ?",
                  (dumps({k: v for k, v in meta.items() if v is not None}), project.id))
        run.counts["projects_new"] += 1
        db.audit(actor, "project.provider_metadata", "project", project.id,
                 {"created": True, "name": name, "instructions_set": instructions is not None})
        return
    meta = loads(row["metadata"], {}) or {}
    before = dict(meta)
    changed: list[str] = []
    details: dict[str, Any] = {}
    c.execute("UPDATE projects SET last_seen_at = ?, last_synced_at = ? WHERE id = ?", (now, now, project.id))
    if name:
        meta["provider_name"] = name
        meta["provider_name_observed_at"] = run.observed_at
        if _name_user_owned(row, meta):
            taken = {alias_key(row["current_name"])} | {
                alias_key(a["alias"]) for a in c.execute("SELECT alias FROM project_aliases WHERE project_id = ?",
                                                         (project.id,)).fetchall()}
            if alias_key(name) not in taken:
                c.execute("INSERT OR IGNORE INTO project_aliases (project_id, alias, source, created_at) "
                          "VALUES (?,?,?,?)", (project.id, name, "provider", now))
                changed.append("alias")
                details["alias"] = name
        elif not row["name_known"]:
            c.execute("UPDATE projects SET original_name = ?, current_name = ?, name_known = 1 WHERE id = ?",
                      (name, name, project.id))
            meta.update(name_source="provider", name_updated_at=now)
            changed.append("name")
            details.update(previous_name=None, name=name)
        elif name != row["current_name"]:
            if meta.get("name_source") == "provider" and alias_key(row["current_name"]) != alias_key(name):
                c.execute("INSERT OR IGNORE INTO project_aliases (project_id, alias, source, created_at) "
                          "VALUES (?,?,?,?)", (project.id, row["current_name"], "previous_name", now))
            c.execute("UPDATE projects SET current_name = ? WHERE id = ?", (name, project.id))
            meta.update(name_source="provider", name_updated_at=now)
            changed.append("name")
            details.update(previous_name=row["current_name"], name=name)
        elif meta.get("name_source") == "url_slug":
            meta["name_source"] = "provider"
    if instructions is not None:
        user_owned = row["instructions"] is not None and meta.get("instructions_source") != "provider"
        if not user_owned:
            if instructions != row["instructions"]:
                c.execute("UPDATE projects SET instructions = ? WHERE id = ?", (instructions, project.id))
                changed.append("instructions")
            meta["instructions_source"] = "provider"
    if meta != before:
        c.execute("UPDATE projects SET metadata = ? WHERE id = ?", (dumps(meta), project.id))
    if changed:
        run.counts["projects_updated"] += 1
        db.audit(actor, "project.provider_metadata", "project", project.id, {"fields": changed, **details})


# --------------------------------------------------------------------------- user-provided project metadata


class MetadataError(ValueError):
    """One project metadata entry is invalid."""


def slug_to_name(slug: str) -> str | None:
    """'rsu-taxes-planning' -> 'Rsu Taxes Planning' (a hint only; slugs lose case and non-ASCII text)."""
    words = [w for w in re.split(r"[-_]+", slug or "") if w]

    def cap(w: str) -> str:
        if len(w) <= 4 and any(ch.isdigit() for ch in w):
            return w.upper()  # 3d -> 3D, p1s -> P1S
        return w[:1].upper() + w[1:]

    return " ".join(cap(w) for w in words) or None


def parse_project_url(url: str) -> tuple[str, str | None]:
    """Parse a chatgpt.com project (or project-conversation) URL -> (project_id, slug or None).

    Accepts `https://chatgpt.com/g/g-p-<32hex>-<slug>/project`, `.../g/g-p-<32hex>-<slug>/c/<conversation id>`
    and the bare `.../g/g-p-<32hex>`. Raises `MetadataError` for anything else.
    """
    if not isinstance(url, str) or len(url) > 2048:
        raise MetadataError("url must be a string")
    parts = urlsplit(url.strip())
    if parts.scheme not in ("https", "http") or (parts.hostname or "").lower() not in _CHATGPT_HOSTS:
        raise MetadataError("not a chatgpt.com URL")
    m = _URL_PROJECT_RE.match(parts.path)
    if not m:
        raise MetadataError("not a ChatGPT project URL (expected /g/g-p-<id>-<slug>/project)")
    return m.group(1).lower(), (m.group(2) or None)


def _validate_project_id(pid: Any) -> tuple[str, str | None]:
    if not isinstance(pid, str):
        raise MetadataError("id must be a string")
    pid = pid.strip()
    m = _PROJECT_ID_WITH_SLUG_RE.match(pid)
    if m:
        return m.group(1).lower(), m.group(2)
    if not PROJECT_ID_RE.match(pid):
        raise MetadataError("id must look like g-p-<id>")
    return pid, None


@dataclass
class _MetaEntry:
    id: str
    name: str | None
    name_source: str | None  # user | url_slug
    slug: str | None
    instructions: str | None
    sharing_status: str | None


def _normalise_entry(raw: Any) -> _MetaEntry:
    if isinstance(raw, str):
        raw = {"url": raw}
    if not isinstance(raw, dict):
        raise MetadataError("entry must be an object")
    pid: str | None = None
    slug: str | None = None
    if raw.get("url"):
        pid, slug = parse_project_url(raw["url"])
    if raw.get("id"):
        rid, rslug = _validate_project_id(raw["id"])
        if pid is not None and rid != pid:
            raise MetadataError("id and url refer to different projects")
        pid, slug = rid, slug or rslug
    if pid is None:
        raise MetadataError("entry needs an id or a project url")
    name = raw.get("name")
    if name is not None and not isinstance(name, str):
        raise MetadataError("name must be a string")
    name = " ".join(name.split()) if name else None
    if name and len(name) > 200:
        raise MetadataError("name is too long")
    source = "user" if name else None
    if not name and slug:
        name, source = slug_to_name(slug), "url_slug"
    instructions = raw.get("instructions")
    if instructions is not None and not isinstance(instructions, str):
        raise MetadataError("instructions must be a string")
    sharing = raw.get("sharing_status")
    if sharing is not None:
        if sharing not in {s.value for s in SharingStatus}:
            raise MetadataError("sharing_status must be unknown, private or shared")
    return _MetaEntry(pid, name, source, slug, instructions, sharing)


def apply_project_metadata(db: Database, entries: list[dict[str, Any]], *, actor: str) -> dict[str, Any]:
    """Apply user-supplied project facts (names / instructions / sharing). Returns {updated, created, unchanged, errors}.

    A URL slug only fills a name when no explicit name is given, and never overrides a name the user typed.
    A changed known name keeps the previous name as an alias (`previous_name`). Invalid entries are reported in
    `errors` and skipped; valid ones are applied in one transaction.
    """
    out: dict[str, Any] = {"updated": 0, "created": 0, "unchanged": 0, "errors": []}
    if not isinstance(entries, list):
        out["errors"].append("expected a list of entries")
        return out
    now = utcnow()
    with db.tx() as c:
        for i, raw in enumerate(entries):
            try:
                e = _normalise_entry(raw)
            except MetadataError as err:
                out["errors"].append(f"entry {i}: {err}")
                continue
            row = c.execute("SELECT * FROM projects WHERE id = ?", (e.id,)).fetchone()
            if row is None:
                upsert_project(db, e.id, e.name, instructions=e.instructions,
                               sharing_status=e.sharing_status or "unknown", source="user")
                meta = {"name_source": e.name_source, "url_slug": e.slug, "name_updated_at": now if e.name else None,
                        "instructions_source": "user" if e.instructions is not None else None}
                c.execute("UPDATE projects SET metadata = ? WHERE id = ?",
                          (dumps({k: v for k, v in meta.items() if v is not None}), e.id))
                out["created"] += 1
                db.audit(actor, "project.metadata_applied", "project", e.id, {
                    "created": True, "name": e.name, "name_source": e.name_source,
                    "instructions_set": e.instructions is not None, "sharing_status": e.sharing_status})
                continue

            meta = loads(row["metadata"], {}) or {}
            changed: list[str] = []
            details: dict[str, Any] = {}
            if e.name and e.name != row["current_name"]:
                slug_blocked = (e.name_source == "url_slug" and row["name_known"]
                                and meta.get("name_source") != "url_slug")
                if not slug_blocked:
                    if row["name_known"]:
                        c.execute("INSERT OR IGNORE INTO project_aliases (project_id, alias, source, created_at) "
                                  "VALUES (?,?,?,?)", (e.id, row["current_name"], "previous_name", now))
                        c.execute("UPDATE projects SET current_name = ? WHERE id = ?", (e.name, e.id))
                    else:
                        c.execute("UPDATE projects SET original_name = ?, current_name = ?, name_known = 1 "
                                  "WHERE id = ?", (e.name, e.name, e.id))
                    meta["name_source"] = e.name_source
                    meta["name_updated_at"] = now
                    changed.append("name")
                    details.update({"previous_name": row["current_name"] if row["name_known"] else None,
                                    "name": e.name, "name_source": e.name_source})
            elif e.name and e.name == row["current_name"] and not row["name_known"]:
                c.execute("UPDATE projects SET name_known = 1 WHERE id = ?", (e.id,))
                meta["name_source"] = e.name_source
                changed.append("name")
            elif e.name and e.name == row["current_name"] and e.name_source == "user":
                meta["name_source"] = "user"  # an explicit same-value edit still makes the name the user's
            if e.slug and meta.get("url_slug") != e.slug:
                meta["url_slug"] = e.slug
            if e.instructions is not None:
                meta["instructions_source"] = "user"
                if e.instructions != row["instructions"]:
                    c.execute("UPDATE projects SET instructions = ? WHERE id = ?", (e.instructions, e.id))
                    changed.append("instructions")
            if e.sharing_status is not None and e.sharing_status != row["sharing_status"]:
                c.execute("UPDATE projects SET sharing_status = ? WHERE id = ?", (e.sharing_status, e.id))
                changed.append("sharing_status")
                details["sharing_status"] = e.sharing_status
            if meta != (loads(row["metadata"], {}) or {}):
                c.execute("UPDATE projects SET metadata = ? WHERE id = ?", (dumps(meta), e.id))
            if changed:
                out["updated"] += 1
                db.audit(actor, "project.metadata_applied", "project", e.id, {"fields": changed, **details})
            else:
                out["unchanged"] += 1
    return out


def parse_project_sidecar(path: str | Path, *, max_bytes: int = 5 * 1024**2) -> list[dict[str, Any]]:
    """Read a project-metadata sidecar JSON file.

    Accepted shapes: a list of entries (`{id?, url?, name?, instructions?, sharing_status?}` or URL strings),
    `{"projects": [...]}`, or a mapping `{project_id: name}` / `{project_id: {name, ...}}`.
    """
    p = Path(path)
    if not p.is_file():
        raise ExportError(f"sidecar not found: {p.name}")
    if p.stat().st_size > max_bytes:
        raise UnsafeExportError("sidecar file is too large")
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ExportError(f"sidecar is not valid JSON: {e}") from None
    except RecursionError:
        raise UnsafeExportError("sidecar JSON nesting too deep") from None
    if isinstance(data, dict) and isinstance(data.get("projects"), list):
        data = data["projects"]
    if isinstance(data, dict):
        entries: list[dict[str, Any]] = []
        for k, v in data.items():
            if isinstance(v, str):
                entries.append({"id": k, "name": v})
            elif isinstance(v, dict):
                entries.append({"id": k, **v})
            else:
                raise ExportError("sidecar mapping values must be names or objects")
        return entries
    if not isinstance(data, list):
        raise ExportError("sidecar must be a list of project entries")
    out: list[dict[str, Any]] = []
    for item in data:
        if isinstance(item, str):
            out.append({"url": item})
        elif isinstance(item, dict):
            out.append(item)
        else:
            raise ExportError("sidecar entries must be objects or URL strings")
    return out
