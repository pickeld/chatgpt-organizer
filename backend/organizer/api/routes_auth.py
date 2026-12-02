"""/api/auth/* and /api/health."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from .. import services
from ..storage.db import Database
from .auth import SESSION_COOKIE, AuthManager, actor_for, client_ip, require_user
from .deps import get_db
from .schemas import HealthOut, LoginIn, OkOut, UserOut

public = APIRouter()
router = APIRouter(dependencies=[Depends(require_user)])


@public.get("/health", response_model=HealthOut)
def health(db: Database = Depends(get_db)) -> JSONResponse | dict[str, str]:
    """Liveness for the container healthcheck: no data, no auth."""
    try:
        db.scalar("SELECT 1")
    except Exception:  # noqa: BLE001
        return JSONResponse({"status": "degraded", "version": services.version(), "db": "error"}, status_code=503)
    return {"status": "ok", "version": services.version(), "db": "ok"}


@public.post("/auth/login", response_model=UserOut)
def login(body: LoginIn, request: Request, response: Response, db: Database = Depends(get_db)) -> dict[str, str]:
    auth: AuthManager = request.app.state.auth
    if auth.disabled:
        return {"user": auth.admin_user}
    ip = client_ip(request)
    # Check and reserve in one step: concurrent requests cannot all pass before a failure is counted.
    wait, attempt = auth.limiter.begin(ip)
    if wait is not None:
        db.audit("system", "auth.login_rate_limited", "user", None, {"ip": ip})
        raise HTTPException(429, "too many failed logins; try again later", headers={"Retry-After": str(wait)})
    if not auth.verify_credentials(body.username, body.password):
        # The reservation stays: it is this failure's record.
        db.audit("anonymous", "auth.login_failed", "user", None,
                 {"ip": ip, "user_matched": body.username == auth.admin_user})
        raise HTTPException(401, "invalid username or password")
    auth.limiter.success(ip, attempt)
    response.set_cookie(value=auth.issue(auth.admin_user), **auth.cookie_kwargs())
    db.audit(actor_for(auth.admin_user), "auth.login", "user", auth.admin_user, {"ip": ip})
    return {"user": auth.admin_user}


@router.post("/auth/logout", response_model=OkOut)
def logout(request: Request, response: Response, user: str = Depends(require_user),
           db: Database = Depends(get_db)) -> dict[str, bool]:
    """Ends every session of the admin (single-user app: sessions share one epoch)."""
    auth: AuthManager = request.app.state.auth
    if not auth.disabled:
        auth.revoke_all()
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax",
                           secure=bool(auth.cfg.secure_cookies))
    db.audit(actor_for(user), "auth.logout", "user", user, {})
    return {"ok": True}


@router.get("/auth/me", response_model=UserOut)
def me(user: str = Depends(require_user)) -> dict[str, str]:
    return {"user": user}
