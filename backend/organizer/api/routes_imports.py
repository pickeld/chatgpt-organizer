"""/api/imports, /api/projects/metadata, /api/pipeline/run, /api/jobs."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool

from .. import services
from ..config import Settings
from ..storage.db import Database
from .auth import require_user
from .deps import get_actor, get_db, get_runner
from .jobs import JobContext, JobRunner
from .schemas import ImportRow, JobIdOut, JobOut, MetadataOut, PipelineRunIn, ProjectMetadataIn
from .uploads import receive_upload

log = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_user)])


@router.post("/imports", response_model=JobIdOut)
async def upload_import(request: Request, pipeline: bool = Query(True), actor: str = Depends(get_actor),
                        db: Database = Depends(get_db), runner: JobRunner = Depends(get_runner)) -> dict[str, str]:
    """Upload a ChatGPT export (.zip or conversations JSON); a job imports it, then runs the pipeline."""
    base: Settings = request.app.state.settings
    saved = await receive_upload(request, base.uploads_dir, max_bytes=base.max_upload_bytes)
    app_state = request.app.state

    def job(ctx: JobContext) -> dict[str, Any]:
        try:
            return services.import_and_process(db, app_state.settings, saved.path, actor=actor,
                                               source_name=saved.display_name, pipeline=pipeline,
                                               progress=ctx.progress)
        finally:
            # Imported or not, the raw export must not linger on disk (the content now lives in the database).
            saved.path.unlink(missing_ok=True)

    try:
        # DB writes run in a worker thread: they may wait for the database write lock (a running import),
        # which must never block the event loop.
        await run_in_threadpool(db.audit, actor, "import.upload", "import", None,
                                {"source_name": saved.display_name, "size": saved.size, "kind": saved.kind})
        job_id = await run_in_threadpool(runner.submit, "import", job)
    except BaseException:
        saved.path.unlink(missing_ok=True)
        raise
    return {"job_id": job_id}


@router.get("/imports", response_model=list[ImportRow])
def list_imports(db: Database = Depends(get_db)) -> list[dict[str, Any]]:
    return services.list_imports(db)


@router.post("/projects/metadata", response_model=MetadataOut)
def project_metadata(entries: list[ProjectMetadataIn] = Body(..., max_length=5000), actor: str = Depends(get_actor),
                     db: Database = Depends(get_db)) -> dict[str, Any]:
    """User-supplied project names / instructions / sharing status (the export lacks them)."""
    return services.apply_project_metadata(db, [e.model_dump(exclude_none=True) for e in entries], actor=actor)


@router.post("/pipeline/run", response_model=JobIdOut)
def pipeline_run(request: Request, body: PipelineRunIn | None = None, actor: str = Depends(get_actor),
                 db: Database = Depends(get_db), runner: JobRunner = Depends(get_runner)) -> dict[str, str]:
    from ..pipeline import normalise_stages, run_pipeline

    body = body or PipelineRunIn()
    try:
        stages = normalise_stages(body.stages)
    except ValueError as e:
        raise services.Invalid(str(e)) from e
    app_state = request.app.state

    def job(ctx: JobContext) -> dict[str, Any]:
        return run_pipeline(db, app_state.settings, stages=stages, only_changed=body.only_changed,
                            progress=ctx.progress, actor=actor, on_stage=ctx.set_stage)

    return {"job_id": runner.submit("pipeline", job)}


@router.get("/jobs", response_model=list[JobOut])
def jobs(limit: int = Query(50, ge=1, le=500), db: Database = Depends(get_db)) -> list[dict[str, Any]]:
    return services.list_jobs(db, limit=limit)


@router.get("/jobs/{job_id}", response_model=JobOut)
def job(job_id: str, db: Database = Depends(get_db)) -> dict[str, Any]:
    return services.get_job(db, job_id)


