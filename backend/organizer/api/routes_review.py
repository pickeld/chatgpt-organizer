"""/api/names, /api/overlaps, /api/review."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from .. import services
from ..storage.db import Database
from .auth import require_user
from .deps import get_actor, get_db
from .schemas import NameDecisionIn, NameProposalOut, NameRow, OverlapOut, ReviewIn, ReviewOut, ReviewPage

router = APIRouter(dependencies=[Depends(require_user)])


@router.get("/names", response_model=list[NameRow])
def names(db: Database = Depends(get_db)) -> list[dict[str, Any]]:
    return services.list_names(db)


@router.post("/names/{project_id}/decision", response_model=NameProposalOut)
def name_decision(project_id: str, body: NameDecisionIn, actor: str = Depends(get_actor),
                  db: Database = Depends(get_db)) -> dict[str, Any]:
    """Approve (becomes a rename plan item; never applied silently) or reject a proposal."""
    return services.name_decision(db, project_id, body.action, name=body.name, actor=actor)


@router.get("/overlaps", response_model=list[OverlapOut])
def overlaps(db: Database = Depends(get_db)) -> list[dict[str, Any]]:
    return services.list_overlaps(db)


@router.get("/review", response_model=ReviewPage)
def review(limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
           db: Database = Depends(get_db)) -> dict[str, Any]:
    return services.review_queue(db, limit=limit, offset=offset, preview=True)


@router.post("/review/{conversation_id}", response_model=ReviewOut)
def review_submit(conversation_id: str, body: ReviewIn, actor: str = Depends(get_actor),
                  db: Database = Depends(get_db)) -> dict[str, Any]:
    return services.submit_review(db, conversation_id, body.action, project_id=body.project_id, note=body.note,
                                  reviewer=actor, result_id=body.result_id)
