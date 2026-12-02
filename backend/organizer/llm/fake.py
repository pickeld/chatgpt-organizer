"""Deterministic fake LLM for tests: a handler maps (purpose, messages, schema) -> dict."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .base import LLMError, Message, T

Handler = Callable[[str, list[Message], type], dict[str, Any]]


class FakeLLM:
    def __init__(self, handler: Handler, model_version: str = "fake:test"):
        self.handler = handler
        self.model_version = model_version
        self.calls: list[tuple[str, list[Message]]] = []

    async def complete_json(self, messages: list[Message], schema: type[T], *, purpose: str,
                            model: str | None = None, temperature: float = 0.0,
                            metadata: dict[str, Any] | None = None) -> T:
        self.calls.append((purpose, messages))
        try:
            return schema.model_validate(self.handler(purpose, messages, schema))
        except Exception as e:
            raise LLMError(f"{purpose}: {e}") from e
