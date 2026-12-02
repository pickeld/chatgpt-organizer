"""/api/plans, /api/operations, /api/audit."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, Query, Response

from .. import services
from ..config import Settings
from ..storage.db import Database
from .auth import require_user
from .deps import get_actor, get_db, get_settings
from .schemas import (
    AuditPage,
    MarkIn,
    OperationOut,
    OperationPage,
    PlanDetailOut,
    PlanIdOut,
    PlanItemRow,
    PlanRow,
)

router = APIRouter(dependencies=[Depends(require_user)])


@router.post("/plans", response_model=PlanIdOut)
def create_plan(_body: dict[str, Any] | None = Body(None), actor: str = Depends(get_actor),
                db: Database = Depends(get_db), settings: Settings = Depends(get_settings)) -> dict[str, str]:
    """Dry-run manifest from the latest results and approved names."""
    return {"plan_id": services.create_plan(db, settings, actor=actor)}


@router.get("/plans", response_model=list[PlanRow])
def plans(db: Database = Depends(get_db)) -> list[dict[str, Any]]:
    return services.list_plans(db)


@router.get("/plans/{plan_id}", response_model=PlanDetailOut)
def plan(plan_id: str, db: Database = Depends(get_db)) -> dict[str, Any]:
    return services.plan_detail(db, plan_id)


@router.post("/plans/{plan_id}/items/{item_id}/mark", response_model=PlanItemRow)
def mark(plan_id: str, item_id: str, body: MarkIn, actor: str = Depends(get_actor),
         db: Database = Depends(get_db)) -> dict[str, Any]:
    return services.mark_plan_item(db, plan_id, item_id, body.status, actor=actor)


@router.get("/plans/{plan_id}/export")
def export(plan_id: str, format: Literal["json", "md", "csv"] = Query("json"),
           db: Database = Depends(get_db)) -> Response:
    content, media, filename = services.export_plan(db, plan_id, format)
    return Response(content, media_type=f"{media}; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.post("/plans/{plan_id}/apply")
def apply(plan_id: str, actor: str = Depends(get_actor), db: Database = Depends(get_db),
          settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    """409 `{detail, reasons}` in dry-run, without an authorized adapter, or with the release gate closed."""
    return services.apply_plan(db, settings, plan_id, actor=actor)


@router.get("/operations", response_model=OperationPage)
def operations(limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
               db: Database = Depends(get_db)) -> dict[str, Any]:
    return services.list_operations(db, limit=limit, offset=offset)


@router.post("/operations/{operation_id}/rollback", response_model=OperationOut)
def rollback(operation_id: str, actor: str = Depends(get_actor), db: Database = Depends(get_db),
             settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return services.rollback(db, settings, operation_id, actor=actor)


@router.get("/audit", response_model=AuditPage)
def audit(limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
          action: str | None = Query(None, max_length=100), db: Database = Depends(get_db)) -> dict[str, Any]:
    return services.list_audit(db, limit=limit, offset=offset, action=action)
