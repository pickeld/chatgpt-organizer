"""Content hashing contract: identical active-branch content => identical hash, across imports."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable


def content_hash(title: str | None, messages: Iterable[tuple[str, str]]) -> str:
    """sha256 over the title and the (role, text) pairs of the ACTIVE branch, in order."""
    h = hashlib.sha256()
    h.update(json.dumps(title or "", ensure_ascii=False).encode())
    for role, text in messages:
        h.update(b"\x1e")
        h.update(json.dumps([role, text], ensure_ascii=False).encode())
    return "sha256:" + h.hexdigest()


ROLE_WEIGHTS = {"user": 2.0, "assistant": 1.0, "tool": 0.3, "system": 0.2}
