"""Local embedders: fastembed (ONNX, multilingual, no data leaves the host) and a hashing fallback."""

from __future__ import annotations

import hashlib
import re
import threading

import numpy as np

from .base import EmbedKind, l2_normalise

_TOKEN = re.compile(r"[\w֐-׿]+", re.UNICODE)
_HEB_PREFIXES = ("וה", "שה", "בה", "לה", "מה", "כש", "ו", "ה", "ב", "ל", "מ", "ש", "כ")


def normalise_token(tok: str) -> str:
    """Lowercase; strip one common Hebrew prefix letter cluster so 'והפרויקט' ~ 'פרויקט'."""
    t = tok.lower()
    if re.match(r"^[֐-׿]+$", t) and len(t) > 3:
        for p in _HEB_PREFIXES:
            if t.startswith(p) and len(t) - len(p) >= 3:
                return t[len(p):]
    return t


def tokens(text: str) -> list[str]:
    return [normalise_token(t) for t in _TOKEN.findall(text or "")]


class HashingEmbedder:
    """Deterministic bag of words + char-trigram hashing. Offline fallback and test embedder.

    Not semantic, but language-agnostic (works on Hebrew and English) and stable.
    """

    def __init__(self, dim: int = 512):
        self.dim = dim
        self.model_id = f"hashing:v1@{dim}"

    def _vec(self, text: str) -> np.ndarray:
        v = np.zeros(self.dim, np.float32)
        for tok in tokens(text):
            feats = [f"w:{tok}"] + [f"c:{tok[i:i + 3]}" for i in range(max(1, len(tok) - 2))]
            for j, f in enumerate(feats):
                h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "little")
                v[h % self.dim] += (1.0 if j == 0 else 0.3) * (1 if (h >> 63) & 1 else -1)
        return v

    def embed(self, texts: list[str], kind: EmbedKind = "passage") -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), np.float32)
        return l2_normalise(np.stack([self._vec(t) for t in texts]))


class FastEmbedEmbedder:
    """fastembed ONNX models. e5 models need 'query: ' / 'passage: ' prefixes."""

    _lock = threading.Lock()

    def __init__(self, model: str = "intfloat/multilingual-e5-large", cache_dir: str | None = None, threads: int = 2):
        from fastembed import TextEmbedding  # optional dependency

        with self._lock:
            self._m = TextEmbedding(model_name=model, cache_dir=cache_dir, threads=threads)
        self._prefix = "e5" in model.lower()
        self.model_id = f"fastembed:{model}"
        self.dim = int(self._m.embedding_size) if hasattr(self._m, "embedding_size") else 0

    def embed(self, texts: list[str], kind: EmbedKind = "passage") -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim or 1), np.float32)
        if self._prefix:
            texts = [f"{kind}: {t}" for t in texts]
        arr = l2_normalise(np.array(list(self._m.embed(texts, batch_size=16)), dtype=np.float32))
        self.dim = arr.shape[1]
        return arr
