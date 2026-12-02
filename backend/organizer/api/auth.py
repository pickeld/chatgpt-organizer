"""Single-admin authentication: argon2 password check, signed session cookie, rate limiting, CSRF guard.

- Login compares the user name in constant time and always runs one argon2 verification (against a dummy
  hash with the same parameters when the user name is wrong), so timing does not reveal which part failed.
- Login attempts are rate limited per client IP and globally (HTTP 429 with Retry-After). An attempt is
  reserved under the limiter's lock *before* the password check and only released when it succeeds, so
  concurrent requests cannot all pass the check before any failure is counted; at most
  `MAX_CONCURRENT_VERIFICATIONS` argon2 checks (64 MiB each) run at once.
- The session cookie is an itsdangerous-signed token (HttpOnly, SameSite=Lax, Secure when configured) that
  carries the user and a session epoch; logout bumps the epoch, which ends every session.
- State-changing requests under /api must send `X-Requested-With: organizer` (a custom header a cross-site
  form cannot send without a CORS preflight, which this app never grants) and, when the browser sends an
  Origin header, it must match the Host.
- `auth.disabled` (tests / local dev only) skips login and logs a loud warning.
"""

from __future__ import annotations

import hmac
import logging
import secrets
import threading
import time
from collections import deque
from typing import Any
from urllib.parse import urlsplit

from argon2 import PasswordHasher, extract_parameters
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import HTTPException, Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from starlette.types import ASGIApp, Receive, Scope, Send

from ..config import AuthCfg
from ..storage.db import Database

log = logging.getLogger(__name__)

SESSION_COOKIE = "organizer_session"
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "organizer"
EPOCH_KEY = "auth_session_epoch"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# argon2 verifications that may run at the same time (each uses the hash's memory cost, 64 MiB by default).
MAX_CONCURRENT_VERIFICATIONS = 2


class AuthConfigError(RuntimeError):
    """The deployment's auth settings are incomplete; the app refuses to start."""


class LoginRateLimiter:
    """Sliding-window attempt counter: per client IP and across all clients.

    `begin(ip)` checks the limits and, when allowed, reserves the attempt in both windows in one locked step.
    A failed attempt keeps its reservation (it is the failure record); `success(ip, token)` releases it and
    clears the IP's failures."""

    def __init__(self, per_ip: int = 5, global_max: int = 30, window_seconds: float = 300.0):
        self.per_ip = per_ip
        self.global_max = global_max
        self.window = window_seconds
        self._ip: dict[str, deque[float]] = {}
        self._all: deque[float] = deque()
        self._lock = threading.Lock()

    def _trim(self, d: deque[float], now: float) -> None:
        while d and now - d[0] > self.window:
            d.popleft()

    def _wait_locked(self, ip: str, now: float) -> int | None:
        self._trim(self._all, now)
        d = self._ip.get(ip)
        if d is not None:
            self._trim(d, now)
            if not d:
                self._ip.pop(ip, None)
                d = None
        waits = []
        if d is not None and len(d) >= self.per_ip:
            waits.append(self.window - (now - d[0]))
        if len(self._all) >= self.global_max:
            waits.append(self.window - (now - self._all[0]))
        return max(1, int(max(waits)) + 1) if waits else None

    def _record_locked(self, ip: str, now: float) -> None:
        self._ip.setdefault(ip, deque()).append(now)
        self._all.append(now)
        if len(self._ip) > 10000:  # bound memory under a distributed attack
            for k in list(self._ip)[:5000]:
                self._ip.pop(k, None)

    def retry_after(self, ip: str) -> int | None:
        """Seconds until another attempt is allowed, or None when allowed now (does not reserve one)."""
        with self._lock:
            return self._wait_locked(ip, time.monotonic())

    def begin(self, ip: str) -> tuple[int | None, float | None]:
        """Check and reserve one attempt atomically: (retry_after, None) when refused, (None, token) when
        allowed. The reservation counts toward both limits until `success(ip, token)` releases it."""
        now = time.monotonic()
        with self._lock:
            wait = self._wait_locked(ip, now)
            if wait is not None:
                return wait, None
            self._record_locked(ip, now)
            return None, now

    def failure(self, ip: str) -> None:
        """Record a failed attempt that was not reserved with `begin`."""
        with self._lock:
            self._record_locked(ip, time.monotonic())

    def success(self, ip: str, token: float | None = None) -> None:
        """A successful login: clear the IP's failures and release its reservation from the global window."""
        with self._lock:
            self._ip.pop(ip, None)
            if token is not None:
                try:
                    self._all.remove(token)
                except ValueError:
                    pass  # already trimmed out of the window


class AuthManager:
    def __init__(self, cfg: AuthCfg, db: Database):
        self.cfg = cfg
        self.db = db
        self.disabled = cfg.disabled
        self.admin_user = cfg.admin_user
        self.max_age = int(cfg.session_max_age_hours * 3600)
        self.limiter = LoginRateLimiter()
        self._hasher = PasswordHasher()
        self._verify_slots = threading.BoundedSemaphore(MAX_CONCURRENT_VERIFICATIONS)
        self._hash: str | None = None
        self._dummy_hash: str | None = None
        self._serializer: URLSafeTimedSerializer | None = None
        if self.disabled:
            log.warning("AUTHENTICATION IS DISABLED (ORGANIZER_AUTH_DISABLED=true): anyone who can reach this "
                        "server can read and change everything. Use only for tests or local development.")
            return
        problems = []
        pw_hash = cfg.admin_password_hash.get_secret_value().strip() if cfg.admin_password_hash else ""
        secret = cfg.session_secret.get_secret_value() if cfg.session_secret else ""
        if not pw_hash:
            problems.append("ORGANIZER_ADMIN_PASSWORD_HASH is not set (create one with `organizer hash-password`)")
        elif not pw_hash.startswith("$argon2"):
            problems.append("ORGANIZER_ADMIN_PASSWORD_HASH is not an argon2 hash (use `organizer hash-password`; "
                            "pass it as `b64:<base64>` if your tooling mangles `$`)")
        if not secret:
            problems.append("ORGANIZER_SESSION_SECRET is not set (any random string of 32+ characters)")
        elif len(secret) < 16:
            problems.append("ORGANIZER_SESSION_SECRET is too short (use 32+ random characters)")
        if not cfg.admin_user:
            problems.append("ORGANIZER_ADMIN_USER is empty")
        if problems:
            raise AuthConfigError("Refusing to start: login is enabled but not configured:\n  - "
                                  + "\n  - ".join(problems)
                                  + "\n(For local development only: ORGANIZER_AUTH_DISABLED=true.)")
        self._hash = pw_hash
        try:
            params = extract_parameters(pw_hash)
            dummy_hasher = PasswordHasher.from_parameters(params)
        except (InvalidHashError, ValueError) as e:
            raise AuthConfigError(f"ORGANIZER_ADMIN_PASSWORD_HASH cannot be parsed: {type(e).__name__}") from e
        self._dummy_hash = dummy_hasher.hash(secrets.token_urlsafe(16))
        self._serializer = URLSafeTimedSerializer(secret, salt="organizer.session.v1")

    # -- credentials --------------------------------------------------------
    def verify_credentials(self, username: str, password: str) -> bool:
        if self.disabled or self._hash is None or self._dummy_hash is None:
            return False
        user_ok = hmac.compare_digest(username.encode("utf-8"), self.admin_user.encode("utf-8"))
        target = self._hash if user_ok else self._dummy_hash
        with self._verify_slots:  # bounds argon2 memory under a burst of logins
            try:
                pw_ok = self._hasher.verify(target, password)
            except (VerifyMismatchError, VerificationError, InvalidHashError):
                pw_ok = False
        return bool(user_ok and pw_ok)

    # -- sessions -----------------------------------------------------------
    def _epoch(self) -> int:
        return int(self.db.kv_get(EPOCH_KEY, 0) or 0)

    def issue(self, user: str) -> str:
        assert self._serializer is not None
        return self._serializer.dumps({"u": user, "e": self._epoch(), "n": secrets.token_hex(8)})

    def read(self, token: str | None) -> str | None:
        if self.disabled:
            return self.admin_user
        if not token or self._serializer is None:
            return None
        try:
            data: Any = self._serializer.loads(token, max_age=self.max_age)
        except (SignatureExpired, BadSignature):
            return None
        if not isinstance(data, dict) or data.get("u") != self.admin_user or data.get("e") != self._epoch():
            return None
        return str(data["u"])

    def revoke_all(self) -> None:
        self.db.kv_set(EPOCH_KEY, self._epoch() + 1)

    def cookie_kwargs(self) -> dict[str, Any]:
        return {"key": SESSION_COOKIE, "max_age": self.max_age, "httponly": True, "samesite": "lax",
                "secure": bool(self.cfg.secure_cookies), "path": "/"}


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def require_user(request: Request) -> str:
    """Dependency for every API route except /api/health and /api/auth/login."""
    auth: AuthManager = request.app.state.auth
    user = auth.read(request.cookies.get(SESSION_COOKIE))
    if not user:
        raise HTTPException(status_code=401, detail="not authenticated")
    return user


def actor_for(user: str) -> str:
    return f"user:{user}"


class CSRFMiddleware:
    """Reject state-changing /api requests without `X-Requested-With: organizer` or from another origin."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] in UNSAFE_METHODS and str(scope["path"]).startswith("/api/"):
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            reason = None
            if headers.get(CSRF_HEADER, "").strip().lower() != CSRF_VALUE:
                reason = "missing header X-Requested-With: organizer"
            else:
                origin = headers.get("origin")
                if origin and origin != "null":
                    host = headers.get("host", "")
                    if urlsplit(origin).netloc.lower() != host.lower():
                        reason = "cross-origin request refused"
                elif origin == "null":
                    reason = "cross-origin request refused"
            if reason:
                await _json(send, 403, {"detail": reason})
                return
        await self.app(scope, receive, send)


async def _json(send: Send, status: int, body: dict[str, Any], headers: list[tuple[bytes, bytes]] | None = None,
                ) -> None:
    import json

    data = json.dumps(body).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode()),
                            *(headers or [])]})
    await send({"type": "http.response.body", "body": data})
