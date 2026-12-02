"""Deterministic grouped splits (spec §17: "split related conversations together to avoid leakage").

A group key (a label's ``group_key``, else the conversation id) is hashed to a number in [0, 1); the number picks
the split. Every member of a group therefore lands in the same split, and the assignment never changes between
runs or machines, so a held-out conversation stays held out.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable

SPLITS = ("train", "calibration", "test")
DEFAULT_FRACTIONS: tuple[float, float, float] = (0.2, 0.4, 0.4)
SALT = "organizer-split-v1"


def _check(fractions: tuple[float, float, float]) -> None:
    if len(fractions) != 3 or any(f < 0 for f in fractions) or abs(sum(fractions) - 1.0) > 1e-9:
        raise ValueError("fractions must be three non-negative numbers summing to 1 (train, calibration, test)")


def unit_hash(key: str, *, salt: str = SALT) -> float:
    d = hashlib.sha256(f"{salt}\x1f{key}".encode()).digest()
    return int.from_bytes(d[:8], "big") / 2**64


def split_of(group_key: str, fractions: tuple[float, float, float] = DEFAULT_FRACTIONS, *,
             salt: str = SALT) -> str:
    """'train' | 'calibration' | 'test' for one group key."""
    _check(fractions)
    u = unit_hash(group_key, salt=salt)
    if u < fractions[0]:
        return "train"
    if u < fractions[0] + fractions[1]:
        return "calibration"
    return "test"


def group_split[T](items: Iterable[T], key: Callable[[T], str],
                fractions: tuple[float, float, float] = DEFAULT_FRACTIONS, *, salt: str = SALT
                ) -> dict[str, list[T]]:
    """Partition items by the split of their group key; items sharing a key always share a split."""
    out: dict[str, list[T]] = {s: [] for s in SPLITS}
    for it in items:
        out[split_of(key(it), fractions, salt=salt)].append(it)
    return out
