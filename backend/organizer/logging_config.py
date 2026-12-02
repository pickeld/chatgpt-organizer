"""Structured JSON logging to stderr. Logs carry ids, counts and timings only: never message bodies or secrets.

Request logs record method, path (no query string: search terms can be private) and status.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import UTC, datetime
from typing import Any

_STD = set(vars(logging.LogRecord("x", 0, "x", 0, "x", None, None))) | {"message", "asctime", "taskName", "color_message"}
_configured = False


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for k, v in record.__dict__.items():
            if k not in _STD and not k.startswith("_"):
                out[k] = v if isinstance(v, str | int | float | bool | type(None)) else str(v)
        if record.exc_info and record.exc_info[0] is not None:
            # Exception type and location only: messages may quote imported content.
            exc_type = record.exc_info[0].__name__
            tb = record.exc_info[2]
            while tb is not None and tb.tb_next is not None:
                tb = tb.tb_next
            out["exc_type"] = exc_type
            if tb is not None:
                out["exc_at"] = f"{tb.tb_frame.f_code.co_filename.rsplit('/', 1)[-1]}:{tb.tb_lineno}"
        return json.dumps(out, ensure_ascii=False)


def configure_logging(level: str | None = None, *, force: bool = False) -> None:
    """Install the JSON handler on the root logger (idempotent)."""
    global _configured
    if _configured and not force:
        return
    lvl = (level or os.environ.get("ORGANIZER_LOG_LEVEL", "INFO")).upper()
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    handler._organizer = True  # type: ignore[attr-defined]
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_organizer", False):
            root.removeHandler(h)
    root.addHandler(handler)
    root.setLevel(lvl)
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    # uvicorn's access log prints query strings (search terms); the app logs requests itself.
    access = logging.getLogger("uvicorn.access")
    access.handlers = []
    access.propagate = False
    access.disabled = True
    for noisy in ("httpx", "httpx2", "httpcore", "apscheduler", "mcp", "python_multipart"):
        logging.getLogger(noisy).setLevel(max(logging.WARNING, root.level))
    _configured = True
