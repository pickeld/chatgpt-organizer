"""/api/projects."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from .. import services
from ..services import ProjectUpdate
from ..storage.db import Database
from .auth import require_user
from .deps import get_actor, get_db
from .schemas import ProjectDetailOut, ProjectRow

router = APIRouter(dependencies=[Depends(require_user)])


@router.get("/projects", response_model=list[ProjectRow])
def projects(db: Database = Depends(get_db)) -> list[dict[str, Any]]:
    return services.list_projects(db)


@router.get("/projects/{project_id}", response_model=ProjectDetailOut)
def project(project_id: str, db: Database = Depends(get_db)) -> dict[str, Any]:
    return services.project_detail(db, project_id)


@router.patch("/projects/{project_id}", response_model=ProjectRow)
def patch_project(project_id: str, body: ProjectUpdate, actor: str = Depends(get_actor),
                  db: Database = Depends(get_db)) -> dict[str, Any]:
    """User-provided facts; a changed known name is kept as an alias."""
    return services.update_project(db, project_id, body, actor=actor)
