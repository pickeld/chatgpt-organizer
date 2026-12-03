"""Pydantic request/response models for the HTTP API (docs/API.md is the contract).

Response models allow extra keys so additive fields (ids, timestamps) pass through; the documented keys are
declared and therefore always present.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Out(BaseModel):
    model_config = ConfigDict(extra="allow")


class In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- auth & status


class LoginIn(In):
    username: str = Field(..., min_length=1, max_length=256)
    password: str = Field(..., min_length=1, max_length=1024)


class UserOut(Out):
    user: str


class OkOut(Out):
    ok: bool = True


class HealthOut(Out):
    status: str
    version: str
    db: str


class LLMStatus(Out):
    provider: str
    model: str | None
    verifier_model: str | None
    configured: bool
    sends_data_off_host: bool
    redaction: bool
    tracing: bool


class EmbeddingsStatus(Out):
    model_id: str
    local: bool


class GateStatus(Out):
    open: bool
    reasons: list[str]


class WriteAdapterStatus(Out):
    name: str
    enabled: bool
    kill_switch: bool
    capabilities: dict[str, bool]
    reason: str | None = None


class LastRun(Out):
    at: str | None
    status: str


RunReason = Literal["interval", "catch_up"]


class SchedulerStatus(Out):
    enabled: bool
    interval_minutes: int
    next_run: str | None
    next_run_reason: RunReason | None = None  # which armed job `next_run` is
    last_run: LastRun | None


class LastImport(Out):
    id: str
    imported_at: str
    source_name: str
    status: str


AuthMode = Literal["bearer_only", "session_context"]
LiveSyncOperation = Literal["list_conversations", "get_conversation", "list_projects", "list_project_conversations",
                            "list_archived_conversations", "session_exchange"]
LiveSyncIssueCode = Literal["token_expired", "blocked_cloudflare", "permission_denied", "rate_limited",
                            "transport_error", "upstream_error", "upstream_changed", "coverage_unverified",
                            "budget_exhausted", "busy", "import_failed", "pipeline_failed", "not_configured",
                            "credential_echo"]


class LiveSyncIssue(Out):
    code: LiveSyncIssueCode
    operation: LiveSyncOperation | None
    http_status: int | None


class RunSummary(Out):
    started_at: str
    finished_at: str
    status: Literal["succeeded", "partial", "failed", "busy"]
    inventory_complete: bool
    requests: int
    conversations_seen: int
    details_fetched: int
    conversations_imported: int | None = None  # absent from summaries stored before batching
    projects_seen: int
    import_id: str | None
    snapshot_id: str | None
    issue: LiveSyncIssue | None


class LiveSyncProgress(Out):
    run_id: str
    job_id: str | None
    job_kind: Literal["chatgpt_sync", "sync"] | None
    started_at: str
    updated_at: str
    stage: Literal["list", "fetch", "import", "verify"]
    conversations_seen: int
    details_total: int | None
    details_fetched: int
    conversations_imported: int
    batches_committed: int
    requests: int
    import_id: str | None
    conversations_classified: int = 0  # accepted conversations with a stored preview result in this run


class ProbeRow(Out):
    operation: LiveSyncOperation
    ok: bool | None
    http_status: int | None
    auth_mode_used: Literal["bearer_only", "session_context", "cookie_exchange"] | None
    schema_ok: bool | None
    reason: str | None


class ProbeReport(Out):
    checked_at: str
    auth_mode: AuthMode
    rows: list[ProbeRow]


class LiveSyncNextRun(Out):
    at: str
    reason: RunReason


class LiveSyncStatus(Out):
    enabled: bool
    configured: bool
    auth_mode: AuthMode
    probe_modes: list[AuthMode]
    last_run: RunSummary | None
    retry_at: str | None
    last_probe: dict[AuthMode, ProbeReport | None]
    running: LiveSyncProgress | None = None
    classification_revision: str | None = None  # opaque; changes whenever classification publishes results
    next_run: LiveSyncNextRun | None = None  # the next eligible automatic live attempt
    backlog: int | None = None  # selected details the latest published checkpoint had not attempted (None: unknown)


class ChatGPTSyncIn(In):
    pass


class ChatGPTProbeIn(In):
    auth_mode: AuthMode


class StatusOut(Out):
    version: str
    mode: Literal["dry_run", "live"]
    llm: LLMStatus
    embeddings: EmbeddingsStatus
    calibration_gate: GateStatus
    write_adapter: WriteAdapterStatus
    scheduler: SchedulerStatus
    last_import: LastImport | None
    live_sync: LiveSyncStatus


class HistogramBin(Out):
    lo: float
    hi: float
    count: int


class Histogram(Out):
    basis: Literal["calibrated", "raw"]
    bins: list[HistogramBin]


class PlanCounts(Out):
    pending: int
    marked_applied: int
    verified: int


class LastEvaluation(Out):
    created_at: str
    metrics: dict[str, Any]
    gate_passed: bool


class StatsOut(Out):
    projects_total: int
    projects_named: int
    projects_unnamed: int
    projects_empty: int
    conversations_total: int
    assigned: int
    unassigned: int
    membership_unknown: int
    analyzed: int
    classified: int
    unclassified: int
    decisions: dict[str, int]
    rename_proposals: int
    overlaps: int
    review_open: int
    plan: PlanCounts
    operations_failed: int
    labels: int
    languages: dict[str, int]
    confidence_histogram: Histogram
    last_evaluation: LastEvaluation | None


# --------------------------------------------------------------------------- jobs & imports


class JobIdOut(Out):
    job_id: str


class JobOut(Out):
    id: str
    kind: str
    status: Literal["queued", "running", "succeeded", "failed"]
    stage: str | None
    progress: float
    message: str | None
    created_at: str
    started_at: str | None
    finished_at: str | None
    error: str | None
    result: Any = None


class ImportRow(Out):
    id: str
    source_name: str
    imported_at: str
    status: str
    snapshot_id: str | None
    stats: dict[str, Any]
    missing_fields: dict[str, Any]
    error: str | None


class ProjectMetadataIn(In):
    id: str | None = Field(None, max_length=200)
    url: str | None = Field(None, max_length=2000)
    name: str | None = Field(None, max_length=200)
    instructions: str | None = Field(None, max_length=20000)
    sharing_status: Literal["unknown", "private", "shared"] | None = None


class MetadataOut(Out):
    updated: int
    created: int
    errors: list[Any]


class PipelineRunIn(In):
    stages: list[Literal["analyze", "embed", "profile", "name", "overlap", "classify", "plan"]] | None = None
    only_changed: bool = True


# --------------------------------------------------------------------------- projects & conversations


class ProjectRow(Out):
    id: str
    current_name: str
    name_known: bool
    suggested_name: str | None
    conversation_count: int
    profile_confidence: float | None
    profile_version: int
    is_empty: bool
    is_ambiguous: bool
    sharing_status: str
    purpose: str | None
    primary_topics: list[str]
    aliases: list[str]
    deep_link: str | None = None


class ConvRow(Out):
    id: str
    title: str | None
    current_project_id: str | None
    current_project_name: str | None
    language: str | None
    created_at: str | None
    updated_at: str | None
    message_count: int
    decision: str | None
    target_project_id: str | None
    target_project_name: str | None
    confidence: float | None
    raw_score: float | None
    verification_status: str | None
    provisional: bool = False  # the latest result is a live sync preview (replaced by the full pass)
    deep_link: str | None  # None when the conversation id is not URL safe (never an unvalidated link)


class ConvPage(Out):
    total: int
    items: list[ConvRow]


class SearchRow(ConvRow):
    score: float


class SearchOut(Out):
    items: list[SearchRow]


class ConvDetail(ConvRow):
    summary: str | None
    primary_intent: str | None
    topics: list[Any]
    entities: list[Any]
    branch_count: int
    is_archived: bool | None
    membership_known: bool
    content_hash: str


class Msg(Out):
    id: str
    role: str
    text: str
    created_at: str | None
    position: int | None
    content_type: str | None


class ResultOut(Out):
    conversation_id: str
    current_project_id: str | None
    current_project_name: str | None
    target_project_id: str | None
    target_project_name: str | None
    raw_score: float | None
    calibrated_confidence: float | None
    confidence_basis: Literal["calibrated", "raw"]
    runner_up_project_id: str | None
    runner_up_project_name: str | None
    runner_up_confidence: float | None
    candidates: list[dict[str, Any]]
    verification_status: str
    verifier_notes: str
    evidence: list[Any]
    contradictions: list[Any]
    reasoning_summary: str
    decision: str
    decision_reasons: list[Any]
    profile_version: int | None
    model_version: str
    calibrator_id: str | None
    content_hash: str
    provisional: bool = False  # from a live sync preview run (kept on superseded history rows)


class ConversationDetailOut(Out):
    conversation: ConvDetail
    messages: list[Msg]
    result: ResultOut | None
    history: list[ResultOut]


class NameProposalOut(Out):
    project_id: str
    current_name: str
    proposed_name: str | None
    confidence: float
    calibrated_confidence: float | None
    evidence: list[Any]
    rationale: str
    status: str
    blocked_reasons: list[Any]


class NameRow(NameProposalOut):
    project_name: str
    conversation_count: int


class OverlapOut(Out):
    project_a: str
    project_b: str
    project_a_name: str
    project_b_name: str
    similarity: float
    relation: str
    suggestion: str
    evidence: dict[str, Any]


class ProjectDetailOut(Out):
    project: ProjectRow
    profile: dict[str, Any] | None
    aliases: list[dict[str, str]]
    representative: list[ConvRow]
    outliers: list[ConvRow]
    name_proposal: NameProposalOut | None
    overlaps: list[OverlapOut]


class NameDecisionIn(In):
    action: Literal["approve", "reject"]
    name: str | None = Field(None, max_length=200)


class ReviewConversation(ConvRow):
    summary: str | None


class ReviewItem(Out):
    conversation: ReviewConversation
    result: ResultOut
    preview: list[Msg]


class ReviewPage(Out):
    total: int
    items: list[ReviewItem]


class ReviewIn(In):
    action: Literal["accept", "choose", "no_match", "skip"]
    project_id: str | None = Field(None, max_length=200)
    note: str | None = Field(None, max_length=2000)
    result_id: str | None = Field(None, max_length=200)  # the result shown; 409 when it is no longer current


class ReviewOut(Out):
    ok: bool
    label_id: str | None
    next_conversation_id: str | None


# --------------------------------------------------------------------------- plans, operations, audit


class PlanIdOut(Out):
    plan_id: str


class PlanRow(Out):
    id: str
    created_at: str
    mode: str
    status: str
    summary: dict[str, Any]


class PlanItemRow(Out):
    id: str
    kind: str
    entity_id: str
    from_value: str | None
    to_value: str | None
    confidence: float | None
    reason: str
    evidence: list[Any]
    idempotency_key: str
    deep_link: str | None
    status: str
    entity_title: str | None
    from_name: str | None
    to_name: str | None
    project_deep_link: str | None


class PlanDetailOut(Out):
    plan: PlanRow
    items: list[PlanItemRow]


class MarkIn(In):
    status: Literal["marked_applied", "skipped", "pending"]


class OperationOut(Out):
    id: str
    idempotency_key: str
    operation_type: str
    entity_id: str
    adapter: str
    previous_state: Any
    new_state: Any
    status: str
    rollback_status: str | None
    error: str | None
    created_at: str
    executed_at: str | None
    verified_at: str | None


class OperationPage(Out):
    total: int
    items: list[OperationOut]


class AuditRow(Out):
    id: int
    ts: str
    actor: str
    action: str
    entity_type: str | None
    entity_id: str | None
    details: dict[str, Any]


class AuditPage(Out):
    total: int
    items: list[AuditRow]


# --------------------------------------------------------------------------- calibration & settings


class EvalRun(Out):
    id: str
    created_at: str
    dataset: str
    split: dict[str, Any]
    metrics: dict[str, Any]
    reliability: list[Any]
    gate_passed: bool
    gate_reasons: list[Any]


class LabelsSummary(Out):
    total: int
    by_source: dict[str, int]
    heldout_needed: int


class Calibrator(Out):
    id: str
    method: str
    trained_on: int
    created_at: str


class CalibrationOut(Out):
    gate: GateStatus
    labels: LabelsSummary
    active_calibrator: Calibrator | None
    last_run: EvalRun | None
    runs: list[EvalRun]


class CalibrationRunIn(In):
    dataset: str = Field("default", min_length=1, max_length=100, pattern=r"^[\w.-]+$")


class LabelsImportOut(Out):
    imported: int
    skipped: int
    errors: list[Any]
