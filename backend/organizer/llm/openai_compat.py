"""OpenAI-compatible chat + embeddings client (OpenRouter by default)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
import numpy as np
from pydantic import ValidationError

from .base import EmbedKind, LLMError, Message, T, l2_normalise
from .redaction import redact
from .tracing import Tracer


def _strip_fences(s: str) -> str:
    s = s.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else s[3:]
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]
    return s.strip()


class OpenAICompatLLM:
    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        model: str,
        *,
        verifier_model: str | None = None,
        timeout: float = 90,
        max_concurrency: int = 4,
        redact_outbound: bool = True,
        tracer: Tracer | None = None,
        label: str = "openrouter",
    ):
        if not base_url or not model:
            raise ValueError("base_url and model are required")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.verifier_model = verifier_model or model
        self.model_version = f"{label}:{model}"
        self._headers = {"Content-Type": "application/json"}
        if api_key:
            self._headers["Authorization"] = f"Bearer {api_key}"
        self._timeout = timeout
        self._sem = asyncio.Semaphore(max_concurrency)
        self._redact = redact_outbound
        self._tracer = tracer or Tracer()

    async def complete_json(
        self,
        messages: list[Message],
        schema: type[T],
        *,
        purpose: str,
        model: str | None = None,
        temperature: float = 0.0,
        metadata: dict[str, Any] | None = None,
    ) -> T:
        model = model or self.model
        msgs = [
            {"role": m["role"], "content": redact(m["content"]) if self._redact else m["content"]}
            for m in messages
        ]
        schema_json = schema.model_json_schema()
        msgs[0]["content"] += (
            "\n\nReturn ONLY a JSON object that matches this JSON schema (no prose, no code fences):\n"
            + json.dumps(schema_json, ensure_ascii=False)
        )
        last_err = ""
        for attempt in range(3):
            body: dict[str, Any] = {
                "model": model,
                "messages": msgs,
                "temperature": temperature,
                "response_format": {"type": "json_object"},
                "usage": {"include": True},
            }
            started = time.time()
            text, usage, err = "", None, None
            try:
                async with self._sem, httpx.AsyncClient(timeout=self._timeout) as client:
                    r = await client.post(f"{self.base_url}/chat/completions", headers=self._headers, json=body)
                if r.status_code >= 400:
                    err = f"HTTP {r.status_code}: {r.text[:300]}"
                else:
                    data = r.json()
                    usage = data.get("usage")
                    text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
            except (httpx.HTTPError, ValueError) as e:
                err = f"{type(e).__name__}: {e}"
            self._tracer.generation(
                purpose=purpose,
                model=model,
                started=started,
                ended=time.time(),
                # Unclipped: the tracer redacts the full text first, then clips (a cut key is not recognisable).
                input_preview=msgs[-1]["content"],
                output_preview=text,
                usage=usage,
                error=err,
                metadata={**(metadata or {}), "attempt": attempt},
            )
            if err:
                last_err = err
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            try:
                return schema.model_validate_json(_strip_fences(text))
            except ValidationError as e:
                last_err = f"invalid output: {e.errors()[:3]}"
                msgs = msgs + [
                    {"role": "assistant", "content": text[:4000]},
                    {"role": "user", "content": f"That output was invalid ({last_err}). Return corrected JSON only."},
                ]
        raise LLMError(f"{purpose}: {last_err}")


class OpenAICompatEmbedder:
    def __init__(self, base_url: str, api_key: str | None, model: str, dimensions: int = 0, batch: int = 64,
                 redact_outbound: bool = True, label: str = "openrouter"):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.dimensions = dimensions
        self._headers = {"Content-Type": "application/json"}
        if api_key:
            self._headers["Authorization"] = f"Bearer {api_key}"
        self._batch = batch
        self._redact = redact_outbound
        self.dim = dimensions or 0
        self.model_id = f"{label}:{model}" + (f"@{dimensions}" if dimensions else "")

    def embed(self, texts: list[str], kind: EmbedKind = "passage") -> np.ndarray:
        out: list[list[float]] = []
        with httpx.Client(timeout=120) as client:
            for i in range(0, len(texts), self._batch):
                chunk = [redact(t) if self._redact else t for t in texts[i : i + self._batch]]
                chunk = [t if t.strip() else " " for t in chunk]
                body: dict[str, Any] = {"model": self.model, "input": chunk}
                if self.dimensions:
                    body["dimensions"] = self.dimensions
                r = client.post(f"{self.base_url}/embeddings", headers=self._headers, json=body)
                if r.status_code >= 400:
                    raise LLMError(f"embeddings HTTP {r.status_code}: {r.text[:200]}")
                data = sorted(r.json()["data"], key=lambda d: d["index"])
                out.extend(d["embedding"] for d in data)
        arr = l2_normalise(np.array(out, dtype=np.float32)) if out else np.zeros((0, self.dim), np.float32)
        if arr.size:
            self.dim = arr.shape[1]
        return arr

