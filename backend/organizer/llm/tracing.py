"""Minimal Langfuse tracing over OTLP/JSON (no SDK), the convention used by the owner's other services.

Only metadata is traced: purpose, model, latency, token usage, cost and *redacted, clipped* prompt previews.
Previews are redacted on the full text and clipped afterwards; callers pass them unclipped.
Never full conversations, never vectors. Disabled unless LANGFUSE_HOST/PUBLIC/SECRET are all set.
"""

from __future__ import annotations

import base64
import logging
import secrets
import threading
import time
from typing import Any

import httpx

from .redaction import redact

log = logging.getLogger(__name__)
SERVICE = "chatgpt-organizer"
PREVIEW_CHARS = 2000


class Tracer:
    def __init__(self, host: str = "", public_key: str = "", secret_key: str = ""):
        self.enabled = bool(host and public_key and secret_key)
        self._url = host.rstrip("/") + "/api/public/otel/v1/traces" if host else ""
        token = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode() if self.enabled else ""
        self._headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}

    def generation(
        self,
        *,
        purpose: str,
        model: str,
        started: float,
        ended: float,
        input_preview: str,
        output_preview: str,
        usage: dict[str, Any] | None = None,
        error: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if not self.enabled:
            return
        attrs: dict[str, Any] = {
            "langfuse.observation.type": "generation",
            "langfuse.trace.name": purpose,
            "langfuse.observation.model.name": model,
            "gen_ai.request.model": model,
            "langfuse.observation.input": redact(input_preview)[:PREVIEW_CHARS],
            "langfuse.observation.output": redact(output_preview)[:PREVIEW_CHARS],
            "service.name": SERVICE,
        }
        if usage:
            if "prompt_tokens" in usage:
                attrs["gen_ai.usage.input_tokens"] = usage.get("prompt_tokens")
            if "completion_tokens" in usage:
                attrs["gen_ai.usage.output_tokens"] = usage.get("completion_tokens")
            if usage.get("cost") is not None:
                attrs["langfuse.observation.cost_details"] = f'{{"total": {float(usage["cost"])}}}'
        for k, v in (metadata or {}).items():
            attrs[f"langfuse.observation.metadata.{k}"] = str(v)[:200]
        if error:
            attrs["langfuse.observation.level"] = "ERROR"
            attrs["langfuse.observation.status_message"] = redact(error)[:500]  # error is already short
        span = {
            "traceId": secrets.token_hex(16),
            "spanId": secrets.token_hex(8),
            "name": purpose,
            "kind": 1,
            "startTimeUnixNano": str(int(started * 1e9)),
            "endTimeUnixNano": str(int(ended * 1e9)),
            "attributes": [{"key": k, "value": _otel_value(v)} for k, v in attrs.items() if v is not None],
            "status": {"code": 2 if error else 1},
        }
        body = {
            "resourceSpans": [
                {
                    "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": SERVICE}}]},
                    "scopeSpans": [{"scope": {"name": SERVICE}, "spans": [span]}],
                }
            ]
        }
        threading.Thread(target=self._post, args=(body,), daemon=True).start()

    def _post(self, body: dict[str, Any]) -> None:
        try:
            httpx.post(self._url, json=body, headers=self._headers, timeout=5)
        except Exception as e:  # tracing must never break the app
            log.debug("langfuse trace failed: %s", e)


def _otel_value(v: Any) -> dict[str, Any]:
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    return {"stringValue": str(v)}


def now() -> float:
    return time.time()
