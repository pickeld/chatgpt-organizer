"""Helpers shared by the importer tests (synthetic data only)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def msg(role: str, text: str | None = None, *, t: float | None = 1750000000.0, content: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None, name: str | None = None, recipient: str = "all") -> dict[str, Any]:
    """A raw export message object."""
    return {
        "author": {"role": role, "name": name, "metadata": {}},
        "create_time": t,
        "content": content if content is not None else {"content_type": "text", "parts": [text]},
        "metadata": metadata or {},
        "recipient": recipient,
    }


def linear_conv(cid: str, messages: list[dict[str, Any]], **fields: Any) -> dict[str, Any]:
    """A raw conversation with a linear mapping root -> m0 -> m1 ...; current_node = last node."""
    mapping: dict[str, Any] = {"root": {"id": "root", "message": None, "parent": None, "children": []}}
    parent = "root"
    for i, m in enumerate(messages):
        nid = f"{cid}-n{i}"
        mapping[nid] = {"id": nid, "message": {"id": nid, **m}, "parent": parent, "children": []}
        mapping[parent]["children"].append(nid)
        parent = nid
    conv: dict[str, Any] = {
        "conversation_id": cid, "id": cid, "title": f"Title {cid}", "create_time": 1750000000.0,
        "update_time": 1750000100.0, "mapping": mapping, "current_node": parent,
        "conversation_template_id": None, "gizmo_type": None, "is_archived": False,
    }
    conv.update(fields)
    return conv


def write_json(path: Path, data: Any) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path
