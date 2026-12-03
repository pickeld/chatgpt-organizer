"""FastAPI application factory (`uvicorn organizer.api.app:create_app --factory`).

Wires the database, auth, the job runner, the scheduler, the MCP endpoint (/mcp) and the built SPA, plus
security headers, CSRF protection, request-size limits and structured request logging.
"""

from __future__ import annotations

import hmac
import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .. import services
from ..config import Settings, load_settings
from ..logging_config import configure_logging
from ..storage.db import open_db
from .auth import AuthManager, CSRFMiddleware, _json
from .jobs import JobRunner

log = logging.getLogger("organizer.api")

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_FRONTEND_DIST = REPO_ROOT / "frontend" / "dist"
JSON_BODY_LIMIT = 10 * 1024 * 1024
UPLOAD_PATHS = ("/api/imports", "/api/labels/import")

CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; script-src 'self'; "
       "connect-src 'self'; font-src 'self' data:; object-src 'none'; base-uri 'self'; form-action 'self'; "
       "frame-ancestors 'none'")
SECURITY_HEADERS = [
    (b"content-security-policy", CSP.encode()),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-content-type-options", b"nosniff"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
]


class SecurityHeadersMiddleware:
    """Security headers on every response; `Cache-Control: no-store` on API answers (private data)."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        is_api = str(scope["path"]).startswith(("/api", "/mcp"))

        async def wrapped(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {k.lower() for k, _ in headers}
                headers += [(k, v) for k, v in SECURITY_HEADERS if k not in present]
                # COOP is only honoured on trustworthy origins; over the LAN's plain HTTP browsers log an error.
                if scope.get("scheme") == "https" and b"cross-origin-opener-policy" not in present:
                    headers.append((b"cross-origin-opener-policy", b"same-origin"))
                if is_api and b"cache-control" not in present:
                    headers.append((b"cache-control", b"no-store"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, wrapped)


class BodyLimitMiddleware:
    """Cap request bodies under /api: by the declared Content-Length, and by counting the bytes as they arrive.

    Counting covers bodies without a Content-Length (`Transfer-Encoding: chunked`), which would otherwise be
    read and buffered in full (before the auth dependency runs) whatever their size. Once the running total
    passes the limit the client gets 413, the app sees a disconnect, and anything the app sends afterwards is
    dropped."""

    def __init__(self, app: ASGIApp, upload_limit: int):
        self.app = app
        self.upload_limit = upload_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not str(scope["path"]).startswith("/api/"):
            await self.app(scope, receive, send)
            return
        limit = self.upload_limit + 64 * 1024 if scope["path"] in UPLOAD_PATHS else JSON_BODY_LIMIT
        detail = {"detail": f"request body too large (limit {limit} bytes)"}
        for k, v in scope["headers"]:
            if k == b"content-length":
                try:
                    too_big = int(v) > limit
                except ValueError:
                    too_big = True
                if too_big:
                    await _json(send, 413, detail)
                    return

        state = {"received": 0, "started": False, "rejected": False}

        async def counted_receive() -> Message:
            if state["rejected"]:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                state["received"] += len(message.get("body", b""))
                if state["received"] > limit:
                    state["rejected"] = True
                    if not state["started"]:
                        state["started"] = True
                        await _json(send, 413, detail)
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            if state["rejected"]:
                return  # the 413 already answered this request
            if message["type"] == "http.response.start":
                state["started"] = True
            await send(message)

        try:
            await self.app(scope, counted_receive, guarded_send)
        except Exception:
            if not state["rejected"]:
                raise
            # The app failed on the disconnect we simulated; the client already has its 413.


class AccessLogMiddleware:
    """One structured log line per request: method, path (no query string), status, duration."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        status = {"code": 500}

        async def wrapped(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, wrapped)
        finally:
            path = str(scope["path"])
            if path != "/api/health":
                log.info("request", extra={"method": scope["method"], "path": path[:300], "status": status["code"],
                                           "ms": round((time.perf_counter() - start) * 1000, 1),
                                           "client": (scope.get("client") or ("?",))[0]})


class MCPGate:
    """ASGI endpoint for /mcp: constant-time bearer check, then the MCP streamable HTTP app."""

    def __init__(self, token: str | None, app: ASGIApp | None):
        self.token = token.encode() if token else None
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.app is None or self.token is None:
            await _json(send, 404, {"detail": "MCP endpoint disabled: no ORGANIZER_MCP_TOKEN configured"})
            return
        auth = b""
        for k, v in scope.get("headers", []):
            if k == b"authorization":
                auth = v
                break
        scheme, _, presented = auth.partition(b" ")
        ok = scheme.lower() == b"bearer" and hmac.compare_digest(presented.strip(), self.token)
        if not ok:
            await _json(send, 401, {"detail": "missing or invalid bearer token"},
                        headers=[(b"www-authenticate", b'Bearer realm="organizer-mcp"')])
            return
        if scope.get("path") == "/mcp/":  # clients often configure the URL with a trailing slash
            scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        await self.app(scope, receive, send)


def _frontend_dist() -> Path:
    return Path(os.environ.get("ORGANIZER_FRONTEND_DIST") or DEFAULT_FRONTEND_DIST)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app. Raises `AuthConfigError` when login is enabled but not configured."""
    configure_logging()
    base = settings or load_settings()
    for d in (base.data_dir, base.uploads_dir, base.inbox_dir):
        d.mkdir(parents=True, exist_ok=True)
    db = open_db(base.db_path)
    auth = AuthManager(base.auth, db)  # refuses to start when misconfigured
    effective = services.effective_settings(db, base)
    runner = JobRunner(db, uploads_dir=base.uploads_dir)

    scheduler = None
    if base.scheduler_enabled:
        from ..scheduler.jobs import SyncScheduler

        scheduler = SyncScheduler(db, runner, lambda: app.state.settings)

    mcp_token = base.auth.mcp_token.get_secret_value() if base.auth.mcp_token else None
    mcp_server = None
    mcp_http: ASGIApp | None = None
    if mcp_token:
        from ..mcp.server import build_server, transport_security

        mcp_server = build_server(base, db=db, get_settings=lambda: app.state.settings,
                                  submit_job=lambda kind, fn: runner.submit(kind, fn))
        mcp_http = mcp_server.streamable_http_app(streamable_http_path="/mcp", stateless_http=True,
                                                  json_response=True, transport_security=transport_security(base))

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        runner.start()
        if scheduler is not None:
            scheduler.start()
        async with AsyncExitStack() as stack:
            if mcp_server is not None:
                await stack.enter_async_context(mcp_server.session_manager.run())
            log.info("organizer started", extra={
                "version": services.version(), "mode": "dry_run" if effective.organizer.execution.dry_run else "live",
                "auth": "disabled" if auth.disabled else "enabled", "mcp": mcp_server is not None,
                "scheduler": scheduler is not None})
            try:
                yield
            finally:
                if scheduler is not None:
                    scheduler.shutdown()
                runner.stop()
                log.info("organizer stopped")

    app = FastAPI(title="ChatGPT Organizer", version=services.version(), lifespan=lifespan, docs_url=None,
                  redoc_url=None, openapi_url="/api/openapi.json")
    app.state.base_settings = base
    app.state.settings = effective
    app.state.db = db
    app.state.auth = auth
    app.state.runner = runner
    app.state.scheduler = scheduler
    app.state.mcp = mcp_server

    _install_error_handlers(app)

    from . import (
        routes_auth,
        routes_calibration,
        routes_chatgpt,
        routes_conversations,
        routes_imports,
        routes_plans,
        routes_projects,
        routes_review,
        routes_status,
    )

    app.include_router(routes_auth.public, prefix="/api")
    for mod in (routes_auth, routes_status, routes_imports, routes_projects, routes_conversations, routes_review,
                routes_plans, routes_calibration, routes_chatgpt):
        app.include_router(mod.router, prefix="/api")

    gate = MCPGate(mcp_token, mcp_http)
    app.router.routes.append(Route("/mcp", endpoint=gate))
    app.router.routes.append(Route("/mcp/", endpoint=gate))
    _install_spa(app)

    # Middleware: the last added runs first.
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(BodyLimitMiddleware, upload_limit=base.max_upload_bytes)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(AccessLogMiddleware)
    return app


def _install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(services.ServiceError)
    async def service_error(_req: Request, exc: services.ServiceError) -> JSONResponse:
        return JSONResponse({"detail": exc.detail, **exc.extra}, status_code=exc.status,
                            headers=getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def validation_error(_req: Request, exc: RequestValidationError) -> JSONResponse:
        # A string `detail` like every other error; never echo submitted values (could be a password).
        errors = [{"loc": [str(p) for p in e.get("loc", ())], "msg": e.get("msg", ""), "type": e.get("type", "")}
                  for e in exc.errors()]
        detail = "; ".join(f"{'.'.join(e['loc'])}: {e['msg']}" for e in errors) or "invalid request"
        return JSONResponse({"detail": detail, "errors": errors}, status_code=422)

    @app.exception_handler(Exception)
    async def unhandled(_req: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled error", exc_info=exc)
        return JSONResponse({"detail": "internal error"}, status_code=500)


def _install_spa(app: FastAPI) -> None:
    """Serve the built frontend; unknown client routes get index.html (never /api/* or /mcp*)."""
    dist = _frontend_dist()

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str) -> Any:
        if full_path in ("api", "mcp") or full_path.startswith(("api/", "mcp/")):
            raise HTTPException(404, "not found")
        root = dist.resolve()
        index = root / "index.html"
        if not index.is_file():
            return JSONResponse({"detail": "frontend not built (set ORGANIZER_FRONTEND_DIST)"}, status_code=404)
        if full_path:
            candidate = (root / full_path).resolve()
            if candidate.is_relative_to(root) and candidate.is_file():
                cache = ("public, max-age=31536000, immutable" if full_path.startswith("assets/")
                         else "no-cache")
                return FileResponse(candidate, headers={"Cache-Control": cache})
            if "." in full_path.rsplit("/", 1)[-1]:
                raise HTTPException(404, "not found")  # a missing asset, not a client route
        return FileResponse(index, headers={"Cache-Control": "no-cache"})
