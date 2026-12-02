"""Shared domain models (the contract between modules, the API and the MCP server)."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

NO_MATCH = "NO_MATCH"  # candidate id meaning "no existing project fits"


class Decision(StrEnum):
    AUTO_MOVE = "AUTO_MOVE"            # every gate passed (still only a plan item in dry-run)
    REVIEW = "REVIEW"                  # 0.70-0.89, or failed margin / verification
    NO_CHANGE = "NO_CHANGE"            # below review threshold
    NO_MATCH = "NO_MATCH"              # best answer is "no project"
    ALREADY_CORRECT = "ALREADY_CORRECT"  # target == current project
    BLOCKED = "BLOCKED"                # missing permissions/content/unknown sharing/stale snapshot


class VerificationStatus(StrEnum):
    PASS = "PASS"  # noqa: S105
    FAIL = "FAIL"
    UNSURE = "UNSURE"
    SKIPPED = "SKIPPED"


class SharingStatus(StrEnum):
    UNKNOWN = "unknown"
    PRIVATE = "private"
    SHARED = "shared"


# --------------------------------------------------------------------------- import


class ParsedMessage(BaseModel):
    id: str
    parent_id: str | None = None
    role: str                       # user | assistant | system | tool
    author_name: str | None = None
    content_type: str | None = None
    text: str
    created_at: str | None = None   # ISO-8601 UTC
    on_active_branch: bool = True
    position: int | None = None     # index along the active branch
    metadata: dict[str, Any] = Field(default_factory=dict)


class ParsedConversation(BaseModel):
    id: str
    title: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    project_id: str | None = None          # g-p-... when the source says so
    membership_known: bool = False         # True when the source states membership (incl. none)
    is_archived: bool | None = None
    default_model: str | None = None
    messages: list[ParsedMessage] = Field(default_factory=list)  # all nodes with text, active branch first
    branch_count: int = 1
    active_leaf_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ParsedProject(BaseModel):
    id: str
    name: str | None = None                # None = unknown (the official export has no names)
    instructions: str | None = None
    sharing_status: SharingStatus = SharingStatus.UNKNOWN
    metadata: dict[str, Any] = Field(default_factory=dict)


class ParsedExport(BaseModel):
    source_name: str
    source_sha256: str
    conversations: list[ParsedConversation]
    projects: list[ParsedProject]
    files_seen: list[str] = Field(default_factory=list)
    missing_fields: dict[str, int] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- intelligence


class ConversationAnalysis(BaseModel):
    """Per-conversation understanding (spec §6 steps 1-2)."""

    primary_intent: str
    secondary_topics: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)
    summary: str
    language: str = "unknown"              # he | en | mixed | unknown
    source_message_ids: list[str] = Field(default_factory=list)


class ProjectProfile(BaseModel):
    """Spec §4 profile. Built from a frozen snapshot."""

    project_id: str
    current_name: str
    name_known: bool = True
    suggested_name: str | None = None
    purpose: str | None = None             # None when evidence is insufficient
    primary_topics: list[str] = Field(default_factory=list)
    excluded_topics: list[str] = Field(default_factory=list)
    unique_entities: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    representative_conversation_ids: list[str] = Field(default_factory=list)
    outlier_conversation_ids: list[str] = Field(default_factory=list)
    conversation_count: int = 0
    is_empty: bool = False
    is_ambiguous: bool = False
    profile_confidence: float = 0.0
    profile_version: int = 1
    snapshot_id: str | None = None
    method: str = "heuristic"              # heuristic | llm


class NameProposal(BaseModel):
    project_id: str
    current_name: str
    proposed_name: str | None             # None = keep
    confidence: float
    calibrated_confidence: float | None = None
    evidence: list[str] = Field(default_factory=list)
    rationale: str = ""
    status: str = "review"                 # keep | review | auto_eligible | approved | rejected | applied
    blocked_reasons: list[str] = Field(default_factory=list)


class OverlapReport(BaseModel):
    project_a: str
    project_b: str
    similarity: float
    relation: str                          # duplicate | parent_child | overlapping | distinct
    suggestion: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)


# --------------------------------------------------------------------------- classification


class Candidate(BaseModel):
    project_id: str                        # or NO_MATCH
    retrieval_score: float = 0.0           # fused retrieval score (0-1)
    features: dict[str, float] = Field(default_factory=dict)  # spec §6 feature table, each 0-1
    llm_probability: float | None = None
    combined_score: float = 0.0            # weighted feature score (uncalibrated)
    is_current: bool = False


class Evidence(BaseModel):
    message_id: str
    reason: str


class LLMClassification(BaseModel):
    """Structured output the classifier LLM must return."""

    target_project_id: str                 # one of the candidate ids or NO_MATCH
    probabilities: dict[str, float]        # candidate id -> probability (sums ~1)
    evidence: list[Evidence] = Field(default_factory=list)
    contradictions: list[str] = Field(default_factory=list)
    reasoning_summary: str = ""


class LLMVerification(BaseModel):
    """Structured output of the independent verifier (does not see the classifier's answer)."""

    best_project_id: str                   # verifier's own pick among the candidates or NO_MATCH
    supports_leader: bool | None = None    # filled in by code, not by the model
    confidence: float = 0.0
    contradictions: list[str] = Field(default_factory=list)
    notes: str = ""


class ClassificationResult(BaseModel):
    """Spec §6 structured decision output."""

    id: str | None = None
    conversation_id: str
    current_project_id: str | None
    target_project_id: str | None          # None = NO_MATCH
    raw_score: float | None = None
    calibrated_confidence: float | None    # None when no calibrator is trained
    runner_up_project_id: str | None = None
    runner_up_confidence: float | None = None
    candidates: list[Candidate] = Field(default_factory=list)
    verification_status: VerificationStatus = VerificationStatus.SKIPPED
    verifier_notes: str = ""
    evidence: list[Evidence] = Field(default_factory=list)
    contradictions: list[str] = Field(default_factory=list)
    reasoning_summary: str = ""
    decision: Decision = Decision.NO_CHANGE
    decision_reasons: list[str] = Field(default_factory=list)
    profile_version: int | None = None
    model_version: str = ""
    calibrator_id: str | None = None
    content_hash: str


# --------------------------------------------------------------------------- policy & execution


class PolicyState(BaseModel):
    """Facts about the world the policy engine needs (spec §7 `state`)."""

    target_exists: bool
    target_active: bool = True
    target_shared: bool | None = None      # None = unknown
    permissions_verified: bool
    privacy_verified: bool
    source_unchanged: bool
    already_applied: bool
    content_available: bool = True
    snapshot_fresh: bool = True


class PolicyDecision(BaseModel):
    decision: Decision
    eligible: bool                         # all AUTO_MOVE gates passed
    reasons: list[str] = Field(default_factory=list)  # human readable gate results (failed gates first)


class PlanItem(BaseModel):
    id: str | None = None
    kind: str                              # move | rename
    entity_id: str
    from_value: str | None
    to_value: str | None
    confidence: float | None
    reason: str = ""
    evidence: list[Any] = Field(default_factory=list)
    idempotency_key: str
    deep_link: str | None = None
    status: str = "pending"
