"""/api/conversations and /api/search."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from .. import services
from ..config import Settings
from ..services import ConversationFilters
from ..storage.db import Database
from .auth import require_user
from .deps import get_db, get_settings
from .schemas import ConversationDetailOut, ConvPage, SearchOut

router = APIRouter(dependencies=[Depends(require_user)])


@router.get("/conversations", response_model=ConvPage)
def conversations(
    q: str | None = Query(None, max_length=500),
    project_id: str | None = Query(None, max_length=200),
    decision: str | None = Query(None, max_length=40),
    language: str | None = Query(None, max_length=20),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    sort: str = Query("updated_desc"),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return services.list_conversations(db, ConversationFilters(
        q=q, project_id=project_id, decision=decision, language=language, limit=limit, offset=offset, sort=sort))


@router.get("/conversations/{conversation_id}", response_model=ConversationDetailOut)
def conversation(conversation_id: str, db: Database = Depends(get_db)) -> dict[str, Any]:
    return services.conversation_detail(db, conversation_id)


@router.get("/search", response_model=SearchOut)
def search(q: str = Query(..., min_length=1, max_length=500), limit: int = Query(20, ge=1, le=100),
           db: Database = Depends(get_db), settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return services.search(db, settings, q, limit=limit)
