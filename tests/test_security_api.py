"""API hardening: streamed (chunked) bodies are size-limited (#3); the login rate limit holds under concurrent
requests and argon2 checks are capped (#6)."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient
from organizer.api.app import JSON_BODY_LIMIT, BodyLimitMiddleware, create_app
from organizer.api.auth import MAX_CONCURRENT_VERIFICATIONS, LoginRateLimiter
from test_service_auth import PASSWORD, H, auth_settings, login

MIB = 1024 * 1024


# ---------------------------------------------------------------- #3: body limit without Content-Length


def _run_middleware(path: str, chunks: int, chunk_size: int = MIB, headers: list | None = None):
    """Drive BodyLimitMiddleware with a streamed body; the inner app reads the whole body like FastAPI does."""
    consumed = {"chunks": 0}
    sent: list[dict] = []
    app_saw: dict = {}

    async def inner(scope, receive, send):
        body = b""
        while True:
            m = await receive()
            if m["type"] == "http.disconnect":
                app_saw["disconnect"] = True
                raise RuntimeError("client disconnected")  # what Starlette's request.body() raises
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        app_saw["bytes"] = len(body)
        await send({"type": "http.response.start", "status": 401, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def receive():
        consumed["chunks"] += 1
        more = consumed["chunks"] < chunks
        return {"type": "http.request", "body": b"x" * chunk_size, "more_body": more}

    async def send(m):
        sent.append(m)

    scope = {"type": "http", "method": "POST", "path": path, "headers": headers or []}
    asyncio.run(BodyLimitMiddleware(inner, upload_limit=50 * MIB)(scope, receive, send))
    return consumed["chunks"], sent, app_saw


def test_chunked_body_over_the_limit_is_cut_off_with_413():
    consumed, sent, app_saw = _run_middleware("/api/auth/login", chunks=50)
    assert sent[0]["type"] == "http.response.start" and sent[0]["status"] == 413
    assert len([m for m in sent if m["type"] == "http.response.start"]) == 1  # the app's 401 was dropped
    assert consumed <= JSON_BODY_LIMIT // MIB + 1  # stopped reading at the limit, not after 50 MiB
    assert app_saw.get("disconnect") and "bytes" not in app_saw


def test_chunked_body_under_the_limit_passes():
    consumed, sent, app_saw = _run_middleware("/api/projects/metadata", chunks=3)
    assert sent[0]["status"] == 401 and app_saw["bytes"] == 3 * MIB and consumed == 3


def test_upload_paths_get_the_upload_limit():
    _, sent, app_saw = _run_middleware("/api/imports", chunks=20)
    assert sent[0]["status"] == 401 and app_saw["bytes"] == 20 * MIB


def test_declared_content_length_over_the_limit_is_refused_unread():
    consumed, sent, _ = _run_middleware("/api/auth/login", chunks=1,
                                        headers=[(b"content-length", str(JSON_BODY_LIMIT + 1).encode())])
    assert sent[0]["status"] == 413 and consumed == 0


def test_chunked_request_through_the_app_gets_413(tmp_path):
    def body():
        for _ in range(12):
            yield b" " * MIB

    with TestClient(create_app(auth_settings(tmp_path))) as c:
        r = c.post("/api/auth/login", content=body(), headers={**H, "Content-Type": "application/json"})
        assert r.status_code == 413, r.text
        assert login(c).status_code == 200  # the app still works afterwards


# ---------------------------------------------------------------- #6: login rate limit under concurrency


def test_limiter_reserves_attempts_before_they_finish():
    lim = LoginRateLimiter(per_ip=5, global_max=30)
    tokens = []
    for _ in range(5):
        wait, token = lim.begin("1.2.3.4")
        assert wait is None and token is not None
        tokens.append(token)
    wait, token = lim.begin("1.2.3.4")  # five attempts still in flight: the sixth is refused
    assert wait is not None and wait > 0 and token is None
    assert lim.begin("5.6.7.8")[0] is None  # other clients are unaffected


def test_limiter_global_limit_counts_in_flight_attempts():
    lim = LoginRateLimiter(per_ip=5, global_max=3)
    assert all(lim.begin(f"10.0.0.{i}")[0] is None for i in range(3))
    assert lim.begin("10.0.0.9")[0] is not None


def test_limiter_success_releases_the_reservation():
    lim = LoginRateLimiter(per_ip=2, global_max=2)
    _, t1 = lim.begin("a")
    lim.success("a", t1)
    _, t2 = lim.begin("b")
    _, t3 = lim.begin("b")
    assert t2 is not None and t3 is not None  # a's success freed its global slot


def test_concurrent_wrong_passwords_cannot_bypass_the_limit(tmp_path, monkeypatch):
    """The reviewer's repro: a burst of wrong-password logins from one IP. All of them used to reach the password
    check (30x 401); now only the per-IP limit (5) does, the rest get 429."""
    with TestClient(create_app(auth_settings(tmp_path))) as c:
        auth = c.app.state.auth
        calls = {"n": 0}
        lock = threading.Lock()
        real = auth.verify_credentials

        def slow_verify(user, pw):
            with lock:
                calls["n"] += 1
            time.sleep(0.3)  # argon2 at production cost: every request is in flight at once
            return real(user, pw)

        monkeypatch.setattr(auth, "verify_credentials", slow_verify)
        with ThreadPoolExecutor(max_workers=20) as pool:
            codes = Counter(pool.map(lambda _: login(c, "wrong").status_code, range(20)))
        assert calls["n"] == 5, codes
        assert codes == Counter({401: 5, 429: 15})
        assert login(c, PASSWORD).status_code == 429  # still limited afterwards


def test_argon2_checks_are_capped(tmp_path):
    with TestClient(create_app(auth_settings(tmp_path))) as c:
        auth = c.app.state.auth
        active = {"now": 0, "max": 0}
        lock = threading.Lock()

        class SlowHasher:
            def verify(self, h, pw):
                with lock:
                    active["now"] += 1
                    active["max"] = max(active["max"], active["now"])
                time.sleep(0.1)
                with lock:
                    active["now"] -= 1
                return True

        auth._hasher = SlowHasher()
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: auth.verify_credentials("admin", PASSWORD), range(8)))
        assert active["max"] <= MAX_CONCURRENT_VERIFICATIONS
