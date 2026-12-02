"""Streaming multipart upload to disk with a hard size limit.

The browser's file name is never used as a path: the file is written under a generated name, its type is
taken from its first bytes (zip or JSON), and only a sanitised copy of the original name is kept for display.
"""

from __future__ import annotations

import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import anyio
from fastapi import HTTPException, Request
from python_multipart.multipart import MultipartParser, parse_options_header

MAX_FIELD_BYTES = 64 * 1024
log = logging.getLogger(__name__)


@dataclass
class SavedUpload:
    path: Path
    display_name: str
    size: int
    kind: str  # zip | json


def safe_display_name(name: str | None) -> str:
    base = re.split(r"[\\/]", name or "")[-1]
    base = re.sub(r"[^\w.\- ()\[\]]+", "_", base).strip(" .")
    return base[:120] or "upload"


def sniff_kind(head: bytes) -> str | None:
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "zip"
    stripped = head.removeprefix(b"\xef\xbb\xbf").lstrip()
    if stripped[:1] in (b"[", b"{"):
        return "json"
    return None


async def receive_upload(request: Request, dest_dir: Path, *, max_bytes: int, field: str = "file",
                         allowed: tuple[str, ...] = ("zip", "json")) -> SavedUpload:
    """Stream the multipart part named `field` to `dest_dir`. 413 over `max_bytes`, 415 for other types."""
    ctype = request.headers.get("content-type", "")
    mime, params = parse_options_header(ctype)
    if mime != b"multipart/form-data" or b"boundary" not in params:
        raise HTTPException(415, "expected multipart/form-data with a `file` part")
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes + MAX_FIELD_BYTES:
        raise HTTPException(413, f"upload too large (limit {max_bytes} bytes)")

    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    tmp = dest_dir / f".{stamp}-{secrets.token_hex(8)}.part"

    state: dict[str, object] = {"headers": [], "hname": b"", "hval": b"", "is_file": False, "found": False,
                                "name": None, "field_bytes": 0}
    pending: list[bytes] = []
    size = 0

    def on_part_begin() -> None:
        state.update(headers=[], hname=b"", hval=b"", is_file=False)

    def on_header_field(data: bytes, start: int, end: int) -> None:
        state["hname"] = state["hname"] + data[start:end]  # type: ignore[operator]

    def on_header_value(data: bytes, start: int, end: int) -> None:
        state["hval"] = state["hval"] + data[start:end]  # type: ignore[operator]

    def on_header_end() -> None:
        state["headers"].append((bytes(state["hname"]).lower(), bytes(state["hval"])))  # type: ignore[union-attr,arg-type]
        state.update(hname=b"", hval=b"")

    def on_headers_finished() -> None:
        disp = dict(state["headers"]).get(b"content-disposition", b"")  # type: ignore[arg-type]
        _, opts = parse_options_header(disp)
        name = opts.get(b"name", b"").decode("utf-8", "replace")
        if name == field and b"filename" in opts:
            if state["found"]:
                raise HTTPException(400, f"only one `{field}` part is accepted")
            state["found"] = True
            state["is_file"] = True
            state["name"] = opts[b"filename"].decode("utf-8", "replace")

    def on_part_data(data: bytes, start: int, end: int) -> None:
        nonlocal size
        if state["is_file"]:
            size += end - start
            if size > max_bytes:
                raise HTTPException(413, f"upload too large (limit {max_bytes} bytes)")
            pending.append(bytes(data[start:end]))
        else:
            state["field_bytes"] = int(state["field_bytes"]) + (end - start)  # type: ignore[call-overload]
            if int(state["field_bytes"]) > MAX_FIELD_BYTES:  # type: ignore[call-overload]
                raise HTTPException(413, "form fields too large")

    def on_part_end() -> None:
        state["is_file"] = False

    parser = MultipartParser(params[b"boundary"], {
        "on_part_begin": on_part_begin, "on_part_data": on_part_data, "on_part_end": on_part_end,
        "on_header_field": on_header_field, "on_header_value": on_header_value,
        "on_header_end": on_header_end, "on_headers_finished": on_headers_finished,
    })
    try:
        with tmp.open("wb") as out:
            async for chunk in request.stream():
                parser.write(chunk)
                if pending:
                    data = b"".join(pending)
                    pending.clear()
                    await anyio.to_thread.run_sync(out.write, data)
            parser.finalize()
            if pending:
                out.write(b"".join(pending))
        if not state["found"]:
            raise HTTPException(400, f"missing file part `{field}`")
        if size == 0:
            raise HTTPException(400, "empty upload")
        with tmp.open("rb") as f:
            kind = sniff_kind(f.read(64))
        if kind is None or kind not in allowed:
            raise HTTPException(415, f"unsupported file type (expected {' or '.join(allowed)})")
        final = dest_dir / f"{stamp}-{secrets.token_hex(8)}.{kind}"
        tmp.rename(final)
    except HTTPException:
        tmp.unlink(missing_ok=True)
        raise
    except Exception as e:
        tmp.unlink(missing_ok=True)
        raise HTTPException(400, f"malformed upload ({type(e).__name__})") from e
    return SavedUpload(path=final, display_name=safe_display_name(str(state["name"] or "")), size=size, kind=kind)


def sweep_uploads(dest_dir: Path, *, older_than: float) -> int:
    """Delete regular files in `dest_dir` last modified before `older_than` (epoch seconds). Returns the count.

    Run at startup: an upload belongs to one request or one job of the process that received it, so files a
    previous process left behind (a failed, interrupted or never-run import, a half-written `.part`) are
    orphans holding a full copy of private chat history.
    """
    if not dest_dir.is_dir():
        return 0
    removed = 0
    for p in dest_dir.iterdir():
        try:
            if p.is_file() and not p.is_symlink() and p.stat().st_mtime < older_than:
                p.unlink()
                removed += 1
        except OSError:
            log.warning("could not delete a leftover upload", exc_info=True)
    return removed
