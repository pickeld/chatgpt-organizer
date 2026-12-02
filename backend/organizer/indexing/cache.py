"""Process-wide generation counters for the embeddings table.

Every write to `embeddings` made through this package bumps the counter of its (database, owner_type);
`VectorStore` caches its search matrices per (owner_type, model) and rebuilds them when the counter moved.
Writes made by another process are caught by a cheap row-count / timestamp fingerprint in the store.
"""

from __future__ import annotations

import threading

from ..storage.db import Database

_lock = threading.Lock()
_generations: dict[tuple[str, str], int] = {}


def _db_key(db: Database) -> str:
    return f"mem:{id(db)}" if db.path == ":memory:" else db.path


def bump(db: Database, owner_type: str) -> None:
    with _lock:
        key = (_db_key(db), owner_type)
        _generations[key] = _generations.get(key, 0) + 1


def generation(db: Database, owner_type: str) -> int:
    with _lock:
        return _generations.get((_db_key(db), owner_type), 0)
