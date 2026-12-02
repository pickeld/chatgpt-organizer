"""LLM and embedding interfaces. Every model call in the app goes through these.

Modules must work with `llm=None` (offline heuristic mode) so the pipeline runs without a cloud key.
"""

from __future__ import annotations

from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

import numpy as np
from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)

Message = dict[str, str]  # {"role": "system"|"user"|"assistant", "content": str}


class LLMError(RuntimeError):
    """Model call failed or returned output that does not validate (after retries)."""


@runtime_checkable
class LLMClient(Protocol):
    model_version: str  # e.g. "openrouter:openai/gpt-4.1-mini"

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
        """Return `schema`-validated structured output. Raises LLMError."""
        ...


EmbedKind = Literal["query", "passage"]


@runtime_checkable
class Embedder(Protocol):
    model_id: str  # stored with every vector, e.g. "fastembed:intfloat/multilingual-e5-large"
    dim: int

    def embed(self, texts: list[str], kind: EmbedKind = "passage") -> np.ndarray:
        """Return float32 array (len(texts), dim), L2-normalised rows."""
        ...


def l2_normalise(m: np.ndarray) -> np.ndarray:
    m = np.asarray(m, dtype=np.float32)
    if m.ndim == 1:
        m = m[None, :]
    n = np.linalg.norm(m, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return (m / n).astype(np.float32)
