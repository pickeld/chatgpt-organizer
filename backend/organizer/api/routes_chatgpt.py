"""/api/chatgpt/*: read-only ChatGPT live sync status, `Sync now` and the connection check (probe).

Session auth and CSRF apply like every other route. There is no credential form: credentials come only from the
environment / mounted secret files. Upstream auth failures are job results, never an Organizer 401.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from fastapi.concurrency import run_in_threadpool

from .. import services
from ..config import Settings
from ..scheduler.catch_up import with_schedule
from ..storage.db import Database
from .auth import require_user
from .deps import get_actor, get_db, get_runner, get_settings
from .jobs import JobContext, JobRunner
from .schemas import ChatGPTProbeIn, ChatGPTSyncIn, JobIdOut, LiveSyncStatus

router = APIRouter(prefix="/chatgpt", dependencies=[Depends(require_user)])


def _module() -> Any:
    return services.lazy("discovery.chatgpt_sync")


def _check_cooldown(db: Database) -> None:
    retry_at, left = _module().cooldown(db, now=time.time())
    if retry_at is not None:
        raise services.CoolingDown("ChatGPT rate-limited earlier requests; wait for the cooldown", left, retry_at)


@router.get("/status", response_model=LiveSyncStatus)
def status(request: Request, db: Database = Depends(get_db),
           settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    """Local reads only: never arms a job, never contacts ChatGPT."""
    return with_schedule(services.live_sync_status(db, settings), db, settings,
                         getattr(request.app.state, "scheduler", None))


@router.post("/sync", response_model=JobIdOut, status_code=202)
async def sync(request: Request, _body: ChatGPTSyncIn = Body(default_factory=ChatGPTSyncIn),
               actor: str = Depends(get_actor), db: Database = Depends(get_db),
               runner: JobRunner = Depends(get_runner)) -> dict[str, str]:
    """Queue a live sync (then the incremental pipeline). 409 when disabled or unconfigured; 429 in a cooldown."""
    mod = _module()
    settings: Settings = request.app.state.settings
    if not settings.live_sync.enabled:
        raise services.Conflict("live sync is disabled (ORGANIZER_LIVE_SYNC_ENABLED=false)")
    st = await run_in_threadpool(mod.live_sync_status, db, settings)
    if not st["configured"]:
        raise services.Conflict(f"live sync has no credential configured for {settings.live_sync.auth_mode}")
    await run_in_threadpool(_check_cooldown, db)
    app_state = request.app.state

    def ingest(ctx: JobContext) -> dict[str, Any]:
        return mod.run_live_ingest(db, app_state.settings, actor=actor, progress=ctx.progress, on_stage=ctx.set_stage,
                                   job_id=ctx.job_id, job_kind="chatgpt_sync")

    def job(ctx: JobContext) -> dict[str, Any] | None:
        sched = getattr(app_state, "scheduler", None)  # re-arms or drops the catch-up after this run
        return ingest(ctx) if sched is None else sched.track(lambda: ingest(ctx))

    return {"job_id": await run_in_threadpool(runner.submit, "chatgpt_sync", job, dedupe=True)}


@router.post("/probe", response_model=JobIdOut, status_code=202)
async def probe(request: Request, body: ChatGPTProbeIn, actor: str = Depends(get_actor),
                db: Database = Depends(get_db), runner: JobRunner = Depends(get_runner)) -> dict[str, str]:
    """Queue a connection check for one auth mode. Works while imports are disabled; 409 without credentials."""
    mod = _module()
    settings: Settings = request.app.state.settings
    st = await run_in_threadpool(mod.live_sync_status, db, settings)
    if body.auth_mode not in st["probe_modes"]:
        raise services.Conflict(f"no ChatGPT credential configured for {body.auth_mode}")
    await run_in_threadpool(_check_cooldown, db)
    app_state = request.app.state

    def job(ctx: JobContext) -> dict[str, Any]:
        ctx.progress(0.1, f"checking the ChatGPT connection ({body.auth_mode})")
        try:
            return {"probe": mod.run_probe(db, app_state.settings, body.auth_mode, actor=actor)}
        finally:
            sched = getattr(app_state, "scheduler", None)  # a 429 here stores a cooldown: move or drop the catch-up
            if sched is not None:
                sched.reconcile_safely()

    return {"job_id": await run_in_threadpool(runner.submit, "chatgpt_probe", job, dedupe=True,
                                              dedupe_key=body.auth_mode)}
