"""FastAPI dependencies shared by the route modules."""

from __future__ import annotations

from fastapi import Depends, Request

from ..config import Settings
from ..storage.db import Database
from .auth import actor_for, require_user
from .jobs import JobRunner


def get_db(request: Request) -> Database:
    return request.app.state.db


def get_settings(request: Request) -> Settings:
    """Effective settings (config + env + saved overrides)."""
    return request.app.state.settings


def get_runner(request: Request) -> JobRunner:
    return request.app.state.runner


def get_actor(user: str = Depends(require_user)) -> str:
    return actor_for(user)
