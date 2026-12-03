"""/api/status, /api/stats, /api/settings."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from .. import services
from ..config import Settings
from ..scheduler.catch_up import with_schedule
from ..services import SettingsUpdate
from ..storage.db import Database
from .auth import require_user
from .deps import get_actor, get_db, get_settings
from .schemas import StatsOut, StatusOut

router = APIRouter(dependencies=[Depends(require_user)])


@router.get("/status", response_model=StatusOut)
def status(request: Request, db: Database = Depends(get_db),
           settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    """Local reads only: never arms a job, never contacts ChatGPT."""
    sched = getattr(request.app.state, "scheduler", None)
    out = services.get_status(db, settings, sched.info() if sched is not None else None)
    out["scheduler"] = {"next_run_reason": None, **out["scheduler"]}
    out["live_sync"] = with_schedule(out["live_sync"], db, settings, sched)
    return out


@router.get("/stats", response_model=StatsOut)
def stats(db: Database = Depends(get_db), settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return services.get_stats(db, settings)


@router.get("/settings")
def get_settings_view(db: Database = Depends(get_db), settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    """Effective `organizer` config (no secrets) plus `overrides`."""
    return services.settings_view(db, settings)


@router.put("/settings")
def put_settings(body: SettingsUpdate, request: Request, db: Database = Depends(get_db),
                 actor: str = Depends(get_actor)) -> dict[str, Any]:
    """Tune thresholds / sync interval. `auto_move_threshold` below 0.90 is rejected (422)."""
    before = request.app.state.settings.organizer.sync.interval_minutes
    eff = services.update_settings(db, request.app.state.base_settings, body, actor=actor)
    request.app.state.settings = eff
    sched = getattr(request.app.state, "scheduler", None)
    if sched is not None and eff.organizer.sync.interval_minutes != before:
        sched.reschedule(eff.organizer.sync.interval_minutes)
    return services.settings_view(db, eff)
