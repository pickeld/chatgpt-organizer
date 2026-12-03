"""Confidence calibration (spec §6 step 7, §17): raw combined score -> probability the leader is correct.

Two methods, both monotone non-decreasing in the raw score:

- ``platt``: logistic regression ``p = sigmoid(a * score + b)`` fitted by regularised Newton iterations on
  Platt's smoothed targets (``(N+ + 1) / (N+ + 2)`` and ``1 / (N- + 2)``), with ``a >= 0`` enforced;
- ``isotonic``: pool-adjacent-violators on the (score, correct) pairs, predicted by linear interpolation between
  block boundaries (flat outside the training range).

A calibrator is fitted on human-reviewed labels of the calibration split only (see `evaluation.runner`), stored in
the ``calibrators`` table and used by the pipeline only while the release gate is open.

A calibrator is only valid for the raw-score scale it was fitted on. That scale is identified by
`scoring_fingerprint`: the classifier / verifier / embedder models, the feature weights and the scoring options.
Every classification run records it (``classification_runs.stats.scoring_fingerprint``), every evaluation run
records the one its results came from (``evaluation_runs.config.scoring_fingerprint``), and the release gate
closes when the current pipeline's fingerprint differs from the validated one.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any, overload

import numpy as np

from ..storage.db import Database, dumps, loads, new_id, utcnow

METHODS = ("platt", "isotonic")
_EPS = 1e-6
SCORING_FINGERPRINT_VERSION = 1


def scoring_fingerprint(model_version: str, weights: Mapping[str, float], cfg: Any) -> str:
    """Identity of the raw-score scale: models (classifier, verifier, embedder), weights and scoring options.

    Unlike the pipeline's ``config_fingerprint`` it leaves out project profiles, names and aliases: those change
    with every import and do not change what a raw score means. ``cfg`` is the ``ClassificationCfg``.
    """
    payload = {
        "model": model_version,
        "weights": {k: float(v) for k, v in sorted(weights.items())},
        "top_k": int(cfg.top_k_candidates),
        "allow_no_match": bool(cfg.allow_no_match),
        "verification": bool(cfg.independent_verification),
        "version": SCORING_FINGERPRINT_VERSION,
    }
    return "sf1:" + hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:32]


def run_scoring_fingerprint(db: Database, run_id: str | None) -> str | None:
    """The scoring fingerprint a classification run recorded (None for unknown runs, older runs and live sync
    previews: uncalibrated heuristic scores never become calibration samples)."""
    if not run_id:
        return None
    stats = loads(db.scalar("SELECT stats FROM classification_runs WHERE id = ?", (run_id,)), {}) or {}
    if not isinstance(stats, dict) or stats.get("provisional"):
        return None
    fp = stats.get("scoring_fingerprint")
    return fp if isinstance(fp, str) and fp else None


def current_scoring_fingerprint(db: Database) -> str | None:
    """Fingerprint of the latest succeeded ordinary classification run: the scale today's stored results are on."""
    for r in db.query("SELECT id FROM classification_runs WHERE status = 'succeeded' "
                      "AND COALESCE(json_extract(stats, '$.provisional'), 0) != 1 "
                      "ORDER BY started_at DESC, rowid DESC LIMIT 1"):
        return run_scoring_fingerprint(db, r["id"])
    return None


def _sigmoid(z: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(z, -500, 500)))


def _as_arrays(scores: Sequence[float] | np.ndarray, correct: Sequence[bool | int | float] | np.ndarray
               ) -> tuple[np.ndarray, np.ndarray]:
    x = np.asarray(scores, dtype=np.float64).ravel()
    y = np.asarray(correct, dtype=np.float64).ravel()
    if x.shape != y.shape:
        raise ValueError("scores and labels must have the same length")
    if x.size == 0:
        raise ValueError("cannot fit a calibrator on zero samples")
    if not (np.all(np.isfinite(x)) and np.all((y == 0) | (y == 1))):
        raise ValueError("scores must be finite and labels 0/1")
    return x, y


def fit_platt(x: np.ndarray, y: np.ndarray, *, l2: float = 1e-2, max_iter: int = 100) -> tuple[float, float]:
    """Regularised Newton fit of (a, b); returns a >= 0 (a negative slope collapses to a constant)."""
    n_pos = float(y.sum())
    n_neg = float(y.size - n_pos)
    t = np.where(y > 0.5, (n_pos + 1.0) / (n_pos + 2.0), 1.0 / (n_neg + 2.0))
    a, b = 0.0, math.log((n_pos + 1.0) / (n_neg + 1.0))

    def loss(a_: float, b_: float) -> float:
        p = np.clip(_sigmoid(a_ * x + b_), 1e-12, 1 - 1e-12)
        return float(-np.sum(t * np.log(p) + (1 - t) * np.log(1 - p)) + 0.5 * l2 * (a_ * a_ + b_ * b_))

    cur = loss(a, b)
    for _ in range(max_iter):
        p = _sigmoid(a * x + b)
        w = p * (1 - p)
        g = np.array([np.sum((p - t) * x) + l2 * a, np.sum(p - t) + l2 * b])
        h = np.array([[np.sum(w * x * x) + l2, np.sum(w * x)], [np.sum(w * x), np.sum(w) + l2]])
        try:
            step = np.linalg.solve(h, g)
        except np.linalg.LinAlgError:
            break
        lr = 1.0
        while lr > 1e-8:
            na, nb = a - lr * step[0], b - lr * step[1]
            new = loss(na, nb)
            if new <= cur:
                break
            lr *= 0.5
        if lr <= 1e-8:
            break
        a, b, prev = float(na), float(nb), cur
        cur = new
        if abs(prev - cur) < 1e-12:
            break
    if a < 0:
        a = 0.0
        tm = float(np.clip(t.mean(), _EPS, 1 - _EPS))
        b = math.log(tm / (1 - tm))
    return a, b


def fit_isotonic(x: np.ndarray, y: np.ndarray) -> tuple[list[float], list[float]]:
    """Pool-adjacent-violators. Returns breakpoints (xs, ys) with xs strictly increasing, ys non-decreasing."""
    order = np.argsort(x, kind="mergesort")
    xs, ys = x[order], y[order]
    ux, inv = np.unique(xs, return_inverse=True)
    sums = np.bincount(inv, weights=ys)
    wts = np.bincount(inv).astype(np.float64)
    # blocks: [mean, weight, x_lo, x_hi]
    blocks: list[list[float]] = []
    for i in range(ux.size):
        blocks.append([sums[i] / wts[i], wts[i], float(ux[i]), float(ux[i])])
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            m2, w2, lo2, _ = blocks.pop(-2)
            m1, w1, _, hi1 = blocks.pop()
            w = w1 + w2
            blocks.append([(m1 * w1 + m2 * w2) / w, w, lo2, hi1])
    out_x: list[float] = []
    out_y: list[float] = []
    for m, _w, lo, hi in blocks:
        for xv in (lo, hi) if hi > lo else (lo,):
            out_x.append(xv)
            out_y.append(float(m))
    return out_x, out_y


class Calibrator:
    """Maps raw combined scores to calibrated probabilities. ``Calibrator("platt").fit(scores, correct)``."""

    def __init__(self, method: str = "platt", params: dict[str, Any] | None = None, *, trained_on: int = 0,
                 id: str | None = None, created_at: str | None = None, is_active: bool = False):
        if method not in METHODS:
            raise ValueError(f"unknown calibration method {method!r}")
        self.method = method
        self.params: dict[str, Any] = dict(params or {})
        self.trained_on = trained_on
        self.id = id
        self.created_at = created_at
        self.is_active = is_active

    @property
    def fitted(self) -> bool:
        if self.method == "platt":
            return "a" in self.params and "b" in self.params
        return bool(self.params.get("x"))

    def fit(self, scores: Sequence[float] | np.ndarray, correct: Sequence[bool | int | float] | np.ndarray,
            ) -> Calibrator:
        x, y = _as_arrays(scores, correct)
        if self.method == "platt":
            a, b = fit_platt(x, y)
            self.params = {"a": a, "b": b}
        else:
            xs, ys = fit_isotonic(x, y)
            self.params = {"x": xs, "y": ys}
        self.trained_on = int(x.size)
        return self

    @overload
    def predict(self, scores: float) -> float: ...
    @overload
    def predict(self, scores: Sequence[float] | np.ndarray) -> np.ndarray: ...

    def predict(self, scores: float | Sequence[float] | np.ndarray) -> float | np.ndarray:
        if not self.fitted:
            raise RuntimeError("calibrator is not fitted")
        scalar = np.isscalar(scores)
        x = np.atleast_1d(np.asarray(scores, dtype=np.float64))
        if self.method == "platt":
            p = _sigmoid(float(self.params["a"]) * x + float(self.params["b"]))
        else:
            p = np.interp(x, np.asarray(self.params["x"]), np.asarray(self.params["y"]))
        p = np.clip(p, 0.0, 1.0)
        return float(p[0]) if scalar else p

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "method": self.method, "params": self.params, "trained_on": self.trained_on,
                "created_at": self.created_at, "is_active": self.is_active}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Calibrator:
        params = d.get("params") or {}
        if d.get("method") == "platt" and not all(isinstance(params.get(k), int | float) for k in ("a", "b")):
            raise ValueError("platt calibrator needs numeric a and b")
        if d.get("method") == "isotonic":
            xs, ys = params.get("x") or [], params.get("y") or []
            if len(xs) != len(ys) or not xs or any(b < a for a, b in zip(xs, xs[1:], strict=False)):
                raise ValueError("isotonic calibrator needs matching, sorted x/y breakpoints")
        return cls(str(d.get("method")), params, trained_on=int(d.get("trained_on") or 0), id=d.get("id"),
                   created_at=d.get("created_at"), is_active=bool(d.get("is_active")))

    # ------------------------------------------------------------------ storage
    def save(self, db: Database, *, evaluation_run_id: str | None = None, active: bool = False) -> str:
        """Insert as a new row (calibrators are immutable). `active=True` deactivates every other one."""
        if not self.fitted:
            raise RuntimeError("cannot store an unfitted calibrator")
        self.id = self.id or new_id("cal")
        self.created_at = self.created_at or utcnow()
        with db.tx() as c:
            if active:
                c.execute("UPDATE calibrators SET is_active = 0 WHERE is_active = 1")
            c.execute(
                "INSERT INTO calibrators (id, method, params, trained_on, created_at, is_active, evaluation_run_id) "
                "VALUES (?,?,?,?,?,?,?)",
                (self.id, self.method, dumps(self.params), self.trained_on, self.created_at, int(active),
                 evaluation_run_id),
            )
        self.is_active = active
        return self.id


def log_loss(p: Sequence[float] | np.ndarray, y: Sequence[bool | int | float] | np.ndarray) -> float:
    pp = np.clip(np.asarray(p, dtype=np.float64), _EPS, 1 - _EPS)
    yy = np.asarray(y, dtype=np.float64)
    if pp.size == 0:
        return float("nan")
    return float(-np.mean(yy * np.log(pp) + (1 - yy) * np.log(1 - pp)))


def _from_row(r: Any) -> Calibrator:
    return Calibrator.from_dict({"id": r["id"], "method": r["method"], "params": loads(r["params"], {}),
                                 "trained_on": r["trained_on"], "created_at": r["created_at"],
                                 "is_active": r["is_active"]})


def load_calibrator(db: Database, calibrator_id: str) -> Calibrator | None:
    r = db.one("SELECT * FROM calibrators WHERE id = ?", (calibrator_id,))
    return None if r is None else _from_row(r)


def load_active(db: Database) -> Calibrator | None:
    """The active calibrator, or None (also None when the stored row is unusable)."""
    r = db.one("SELECT * FROM calibrators WHERE is_active = 1 ORDER BY created_at DESC LIMIT 1")
    if r is None:
        return None
    try:
        return _from_row(r)
    except ValueError:
        return None


def deactivate_all(db: Database) -> None:
    with db.tx() as c:
        c.execute("UPDATE calibrators SET is_active = 0 WHERE is_active = 1")
