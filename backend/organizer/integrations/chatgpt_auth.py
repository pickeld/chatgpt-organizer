"""ChatGPT account credentials for the read-only live sync (never the write adapter, never the LLM client).

Credentials are read **at the start of every run** (`load_credentials`), from the environment or a `*_FILE`
(a nonblank variable wins over its file), so rotating a mounted secret file needs no restart. Values never
appear in exceptions, `repr`, logs, settings output, the database or job errors: errors carry a fixed message
and the variable *name* only, never a value or a path.

- `ORGANIZER_CHATGPT_ACCESS_TOKEN[_FILE]`: a ChatGPT account bearer token (not an OpenAI developer `sk-` key).
- `ORGANIZER_CHATGPT_SESSION_COOKIE[_FILE]`: one allowlisted session cookie, either its bare value, `name=value`,
  or the complete split pair `name.0=…; name.1=…`. Mixed, duplicate, incomplete or other cookies are rejected.

Auth modes (no automatic switch between them, no refresh-and-retry after a 401):

- `bearer_only`: the static token when present; otherwise the cookie is exchanged once at `GET /api/auth/session`
  and only the resulting bearer is sent to data endpoints.
- `session_context`: the exchanged bearer *and* the session cookie (never a static token next to a cookie that
  may belong to another account).
"""

from __future__ import annotations

import os
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

AuthMode = Literal["bearer_only", "session_context"]
AUTH_MODES: tuple[AuthMode, ...] = ("bearer_only", "session_context")
AuthUsed = Literal["bearer_only", "session_context", "cookie_exchange"]

ACCESS_TOKEN_ENV = "ORGANIZER_CHATGPT_ACCESS_TOKEN"  # noqa: S105 - a variable name
SESSION_COOKIE_ENV = "ORGANIZER_CHATGPT_SESSION_COOKIE"
SESSION_COOKIE_NAME = "__Secure-next-auth.session-token"
MAX_SECRET_FILE_BYTES = 64 * 1024

_TOKEN_RE = re.compile(r"^[\x21-\x7e]{16,16384}$")
_COOKIE_VALUE_RE = re.compile(r"^[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]{1,8192}$")  # RFC 6265 cookie-octet
_BEARER_PREFIX = re.compile(r"^bearer\s+", re.IGNORECASE)

MaterialState = Literal["absent", "ok", "invalid", "unreadable"]


class CredentialError(Exception):
    """Credentials are missing or unusable for the requested mode. The message never contains a value or path."""

    def __init__(self, code: Literal["not_configured", "invalid"], message: str):
        super().__init__(message)
        self.code = code


class _Secret:
    """A string that never shows itself in `repr`/`str`."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "_Secret('**********')"

    __str__ = __repr__


@dataclass(frozen=True)
class SessionCookie:
    """Validated allowlisted session cookie: one value, or the complete `.0`/`.1` pair."""

    pairs: tuple[tuple[str, _Secret], ...]

    def header(self) -> str:
        return "; ".join(f"{name}={value.reveal()}" for name, value in self.pairs)

    def values(self) -> list[str]:
        return [v.reveal() for _, v in self.pairs]

    def __repr__(self) -> str:
        return f"SessionCookie(names={[n for n, _ in self.pairs]!r})"


@dataclass(frozen=True)
class Credentials:
    """What was configured for this run. `*_state` says why a value is missing without revealing anything."""

    access_token: _Secret | None = None
    session_cookie: SessionCookie | None = None
    token_state: MaterialState = "absent"  # noqa: S105 - a state, not a secret
    cookie_state: MaterialState = "absent"

    def modes(self) -> list[AuthMode]:
        """Modes that have provisioned material (not proof that it works)."""
        out: list[AuthMode] = []
        if self.access_token is not None or self.session_cookie is not None:
            out.append("bearer_only")
        if self.session_cookie is not None:
            out.append("session_context")
        return out

    def configured(self, mode: AuthMode) -> bool:
        return mode in self.modes()

    def secrets(self) -> list[str]:
        out = [self.access_token.reveal()] if self.access_token is not None else []
        if self.session_cookie is not None:
            out += self.session_cookie.values()
        return out

    def __repr__(self) -> str:
        return f"Credentials(token={self.token_state}, cookie={self.cookie_state})"


def _read_material(name: str, env: Mapping[str, str]) -> tuple[str | None, MaterialState]:
    value = env.get(name)
    if value is not None and value.strip():
        return value.strip(), "ok"
    path = env.get(f"{name}_FILE")
    if not path or not path.strip():
        return None, "absent"
    p = Path(path.strip())
    try:
        if not p.exists():
            return None, "absent"  # the mount may provide only the secret this deployment needs
        if not p.is_file() or p.stat().st_size > MAX_SECRET_FILE_BYTES:
            return None, "unreadable"
        text = p.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None, "unreadable"
    if not text:
        return None, "invalid"
    return text, "ok"


def parse_access_token(raw: str) -> _Secret | None:
    v = _BEARER_PREFIX.sub("", raw.strip(), count=1)
    if not _TOKEN_RE.match(v) or v.startswith("sk-"):
        return None
    return _Secret(v)


def parse_session_cookie(raw: str) -> SessionCookie | None:
    """Strictly parse the session cookie material; None when it is not exactly one allowlisted cookie."""
    text = raw.strip()
    if "=" not in text:
        return SessionCookie(((SESSION_COOKIE_NAME, _Secret(text)),)) if _COOKIE_VALUE_RE.match(text) else None
    parts = [p.strip() for p in text.split(";")]
    if any(not p for p in parts):
        return None
    seen: dict[str, str] = {}
    for part in parts:
        name, sep, value = part.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or name in seen or not _COOKIE_VALUE_RE.match(value):
            return None
        seen[name] = value
    whole, split = SESSION_COOKIE_NAME, (f"{SESSION_COOKIE_NAME}.0", f"{SESSION_COOKIE_NAME}.1")
    if set(seen) == {whole}:
        return SessionCookie(((whole, _Secret(seen[whole])),))
    if set(seen) == set(split):
        return SessionCookie(tuple((n, _Secret(seen[n])) for n in split))
    return None


def load_credentials(env: Mapping[str, str] | None = None) -> Credentials:
    """Read and validate the configured credentials now (call once per run, never cache across runs)."""
    env = os.environ if env is None else env
    token_raw, token_state = _read_material(ACCESS_TOKEN_ENV, env)
    cookie_raw, cookie_state = _read_material(SESSION_COOKIE_ENV, env)
    token = parse_access_token(token_raw) if token_raw is not None else None
    if token_raw is not None and token is None:
        token_state = "invalid"  # noqa: S105 - a state, not a secret
    cookie = parse_session_cookie(cookie_raw) if cookie_raw is not None else None
    if cookie_raw is not None and cookie is None:
        cookie_state = "invalid"
    return Credentials(token, cookie, token_state, cookie_state)


def credential_problem(creds: Credentials, mode: AuthMode) -> CredentialError | None:
    """Why `mode` cannot run with these credentials, or None."""
    if creds.configured(mode):
        return None
    names = [ACCESS_TOKEN_ENV, SESSION_COOKIE_ENV] if mode == "bearer_only" else [SESSION_COOKIE_ENV]
    states = {ACCESS_TOKEN_ENV: creds.token_state, SESSION_COOKIE_ENV: creds.cookie_state}
    bad = [n for n in names if states[n] in ("invalid", "unreadable")]
    if bad:
        return CredentialError("invalid", f"configured ChatGPT credential is invalid or unreadable: {', '.join(bad)}")
    return CredentialError("not_configured", f"no ChatGPT credential configured for {mode} "
                                             f"(set {' or '.join(names)}, or the *_FILE variant)")


# --------------------------------------------------------------------------- auth providers


class AuthProvider(Protocol):
    """Headers for data requests. `used` names what is sent (`auth_mode_used` in probe receipts)."""

    used: AuthUsed

    async def headers(self) -> Mapping[str, str]: ...

    async def is_valid(self) -> bool: ...

    def secrets(self) -> list[str]: ...


class StaticBearerAuth:
    used: AuthUsed = "bearer_only"

    def __init__(self, token: _Secret):
        self._token = token

    async def headers(self) -> Mapping[str, str]:
        return {"Authorization": f"Bearer {self._token.reveal()}"}

    async def is_valid(self) -> bool:
        return True

    def secrets(self) -> list[str]:
        return [self._token.reveal()]

    def __repr__(self) -> str:
        return "StaticBearerAuth()"


SessionFetcher = Callable[[str], Awaitable[Any]]


class SessionExchangeError(Exception):
    """The session endpoint answered without a usable access token (`expired`) or in an unknown shape."""

    def __init__(self, kind: Literal["expired", "schema"]):
        super().__init__("session exchange did not return an access token")
        self.kind = kind


@dataclass
class SessionExchangeAuth:
    """Exchange the session cookie once per run for a bearer; optionally keep sending the cookie too.

    A failed exchange is remembered: later requests in the same run raise the same error without asking again.
    """

    cookie: SessionCookie
    fetch_session: SessionFetcher = field(repr=False)
    send_cookie: bool = False
    _token: _Secret | None = field(default=None, repr=False)
    _failure: Exception | None = field(default=None, repr=False)

    @property
    def used(self) -> AuthUsed:  # type: ignore[override]
        return "session_context" if self.send_cookie else "bearer_only"

    @property
    def exchanged(self) -> bool:
        return self._token is not None

    async def exchange(self) -> None:
        if self._token is not None:
            return
        if self._failure is not None:
            raise self._failure
        try:
            await self._exchange()
        except Exception as e:
            self._failure = e
            raise

    async def _exchange(self) -> None:
        data = await self.fetch_session(self.cookie.header())
        if not isinstance(data, dict):
            raise SessionExchangeError("schema")
        raw = data.get("accessToken")
        # Only the token is kept: the rest (the `user` object with the account email, expiry) is dropped here.
        del data
        if raw is None:
            raise SessionExchangeError("expired")  # a signed-out session answers {} or without accessToken
        token = parse_access_token(raw) if isinstance(raw, str) else None
        if token is None:
            raise SessionExchangeError("schema")
        self._token = token

    async def headers(self) -> Mapping[str, str]:
        await self.exchange()
        assert self._token is not None
        out = {"Authorization": f"Bearer {self._token.reveal()}"}
        if self.send_cookie:
            out["Cookie"] = self.cookie.header()
        return out

    async def is_valid(self) -> bool:
        return self._token is not None

    def secrets(self) -> list[str]:
        return self.cookie.values() + ([self._token.reveal()] if self._token is not None else [])


def build_auth(mode: AuthMode, creds: Credentials, fetch_session: SessionFetcher) -> StaticBearerAuth | SessionExchangeAuth:
    """The auth provider for `mode`. Raises `CredentialError` when the mode has no usable material."""
    if (problem := credential_problem(creds, mode)) is not None:
        raise problem
    if mode == "bearer_only":
        if creds.access_token is not None:
            return StaticBearerAuth(creds.access_token)
        assert creds.session_cookie is not None
        return SessionExchangeAuth(creds.session_cookie, fetch_session, send_cookie=False)
    assert creds.session_cookie is not None
    return SessionExchangeAuth(creds.session_cookie, fetch_session, send_cookie=True)
