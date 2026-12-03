"""Build the configured LLM client and embedder from Settings."""

from __future__ import annotations

import logging
import os
import threading

from ..config import EmbeddingsCfg, Settings
from .base import Embedder, LLMClient
from .embeddings import FastEmbedEmbedder, HashingEmbedder
from .openai_compat import OpenAICompatEmbedder, OpenAICompatLLM
from .tracing import Tracer

log = logging.getLogger(__name__)
_embedder_cache: dict[str, Embedder] = {}
_embedder_lock = threading.Lock()  # one build per key: two first callers must not load a local model twice


def make_tracer(s: Settings) -> Tracer:
    lf = s.langfuse
    return Tracer(lf.host, lf.public_key, lf.secret_key.get_secret_value() if lf.secret_key else "")


def llm_status(s: Settings) -> dict[str, object]:
    c = s.organizer.llm
    configured = c.provider != "fake" and bool(c.base_url and c.chat_model) and (
        c.provider == "ollama" or bool(c.api_key and c.api_key.get_secret_value())
    )
    return {
        "provider": c.provider,
        "model": c.chat_model or None,
        "verifier_model": c.verifier_model or c.chat_model or None,
        "configured": configured,
        "sends_data_off_host": configured and c.provider == "openai_compatible",
        "redaction": s.organizer.privacy.redact_sensitive_data,
        "tracing": s.langfuse.enabled,
    }


def make_llm(s: Settings) -> LLMClient | None:
    """None means offline heuristic mode (no key / not configured)."""
    c = s.organizer.llm
    if not llm_status(s)["configured"]:
        return None
    label = "ollama" if c.provider == "ollama" else "openrouter" if "openrouter" in c.base_url else "openai"
    return OpenAICompatLLM(
        c.base_url,
        c.api_key.get_secret_value() if c.api_key else None,
        c.chat_model,
        verifier_model=c.verifier_model or None,
        timeout=c.timeout_seconds,
        max_concurrency=c.max_concurrency,
        redact_outbound=s.organizer.privacy.redact_sensitive_data and c.provider != "ollama",
        tracer=make_tracer(s),
        label=label,
    )


def make_embedder(s: Settings) -> Embedder:
    c = s.organizer.embeddings
    if c.api_key is None and s.organizer.llm.api_key is not None and c.base_url == s.organizer.llm.base_url:
        c = c.model_copy(update={"api_key": s.organizer.llm.api_key})  # same gateway, same key
    key = f"{c.provider}:{c.model}:{c.dimensions}:{c.base_url}:{bool(c.api_key)}"
    if key in _embedder_cache:
        return _embedder_cache[key]
    with _embedder_lock:
        if key in _embedder_cache:
            return _embedder_cache[key]
        emb = _build_embedder(s, c)
        _embedder_cache[key] = emb
    return emb


def _build_embedder(s: Settings, c: EmbeddingsCfg) -> Embedder:
    emb: Embedder
    remote_ok = bool(c.base_url and c.model) and (
        c.provider == "ollama" or bool(c.api_key and c.api_key.get_secret_value())
    )
    if c.provider == "fastembed" or (c.provider in ("openai_compatible", "ollama") and not remote_ok):
        model = c.model if c.provider == "fastembed" and c.model else c.local_fallback_model
        try:
            cache = str(s.data_dir / "models")
            emb = FastEmbedEmbedder(model, cache_dir=cache,
                                    threads=int(os.environ.get("ORGANIZER_EMBED_THREADS", "2")))
        except Exception as e:  # missing optional dependency or model download failure
            log.warning("fastembed unavailable (%s); falling back to hashing embedder", e)
            emb = HashingEmbedder()
    elif c.provider in ("openai_compatible", "ollama"):
        emb = OpenAICompatEmbedder(
            c.base_url,
            c.api_key.get_secret_value() if c.api_key else None,
            c.model,
            dimensions=c.dimensions,
            redact_outbound=s.organizer.privacy.redact_sensitive_data and c.provider != "ollama",
            label="ollama" if c.provider == "ollama" else "openrouter",
        )
    else:
        emb = HashingEmbedder()
    return emb
