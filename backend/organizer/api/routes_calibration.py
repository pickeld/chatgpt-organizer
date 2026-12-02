"""/api/calibration and /api/labels/import."""

from __future__ import annotations

from typing import Any

import anyio
from fastapi import APIRouter, Body, Depends, Request

from .. import services
from ..config import Settings
from ..storage.db import Database
from .auth import require_user
from .deps import get_actor, get_db, get_runner, get_settings
from .jobs import JobContext, JobRunner
from .schemas import CalibrationOut, CalibrationRunIn, JobIdOut, LabelsImportOut
from .uploads import receive_upload

router = APIRouter(dependencies=[Depends(require_user)])
MAX_LABELS_BYTES = 50 * 1024 * 1024


@router.get("/calibration", response_model=CalibrationOut)
def calibration(db: Database = Depends(get_db), settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return services.calibration_overview(db, settings)


@router.post("/calibration/run", response_model=JobIdOut)
def calibration_run(request: Request, body: CalibrationRunIn | None = Body(None), actor: str = Depends(get_actor),
                    db: Database = Depends(get_db), runner: JobRunner = Depends(get_runner)) -> dict[str, str]:
    services.lazy("evaluation.runner")  # 503 now rather than a failed job later
    dataset = (body or CalibrationRunIn()).dataset
    app_state = request.app.state

    def job(ctx: JobContext) -> dict[str, Any]:
        db.audit(actor, "calibration.run", "evaluation", None, {"dataset": dataset})
        return services.run_evaluation(db, app_state.settings, dataset=dataset, progress=ctx.progress)

    return {"job_id": runner.submit("evaluate", job)}


@router.post("/labels/import", response_model=LabelsImportOut)
async def labels_import(request: Request, actor: str = Depends(get_actor),
                        db: Database = Depends(get_db)) -> dict[str, Any]:
    """JSONL lines `{conversation_id, project_id|null, group?}`."""
    services.lazy("evaluation.labels")
    settings: Settings = request.app.state.settings
    saved = await receive_upload(request, settings.uploads_dir, max_bytes=MAX_LABELS_BYTES, allowed=("json",))
    path = saved.path.rename(saved.path.with_suffix(".jsonl"))
    try:
        res = await anyio.to_thread.run_sync(lambda: services.import_labels(db, path))
    finally:
        path.unlink(missing_ok=True)
    db.audit(actor, "labels.import", "labels", None, {"imported": res["imported"], "skipped": res["skipped"]})
    return res
