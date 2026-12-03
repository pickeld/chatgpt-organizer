/**
 * Types for the HTTP API (docs/API.md). Field names match the backend exactly; `null` means unknown.
 * Shared domain shapes mirror backend/organizer/models.py.
 */

export const DECISIONS = ["AUTO_MOVE", "REVIEW", "NO_CHANGE", "NO_MATCH", "ALREADY_CORRECT", "BLOCKED"] as const;
export type Decision = (typeof DECISIONS)[number];

export const VERIFICATION_STATUSES = ["PASS", "FAIL", "UNSURE", "SKIPPED"] as const;
export type VerificationStatus = (typeof VERIFICATION_STATUSES)[number];

export const SHARING_STATUSES = ["unknown", "private", "shared"] as const;
export type SharingStatus = (typeof SHARING_STATUSES)[number];

export const LANGUAGES = ["he", "en", "mixed", "unknown"] as const;
export type Language = (typeof LANGUAGES)[number];

/** Candidate id meaning "no existing project fits". */
export const NO_MATCH = "NO_MATCH";

export interface Paginated<T> {
  total: number;
  items: T[];
}

// ------------------------------------------------------------------ auth & status

/** `{user}`; the backend returns the user name (older builds may return an object). */
export interface MeResponse {
  user: string | { username?: string; name?: string } | null;
}

export interface LlmStatus {
  provider: string;
  model: string | null;
  verifier_model: string | null;
  configured: boolean;
  sends_data_off_host: boolean;
  redaction: boolean;
  tracing: boolean;
}

export interface GateStatus {
  open: boolean;
  reasons: string[];
}

export interface WriteAdapterStatus {
  name: string;
  enabled: boolean;
  kill_switch: boolean;
  capabilities: Record<string, boolean>;
  reason: string | null;
}

/** Why an automatic run is due: the regular interval, or a one-shot catch-up after a run that left work over. */
export type NextRunReason = "interval" | "catch_up";

export interface SchedulerStatus {
  enabled: boolean;
  interval_minutes: number | null;
  /** The earliest armed scheduler job; during a cooldown it can come before the next live attempt. */
  next_run: string | null;
  /** Optional: older servers omit it. */
  next_run_reason?: NextRunReason | null;
  last_run: { at: string | null; status: string | null } | null;
}

export interface ImportRef {
  id: string;
  imported_at: string;
  source_name: string;
  status: string;
}

export type Mode = "dry_run" | "live";

export interface Status {
  version: string;
  mode: Mode;
  llm: LlmStatus;
  embeddings: { model_id: string | null; local: boolean };
  calibration_gate: GateStatus;
  write_adapter: WriteAdapterStatus;
  scheduler: SchedulerStatus;
  last_import: ImportRef | null;
  live_sync: LiveSyncStatus;
}

// ------------------------------------------------------------------ live sync (read-only ChatGPT reader)

export const AUTH_MODES = ["bearer_only", "session_context"] as const;
export type AuthMode = (typeof AUTH_MODES)[number];

/** Which credential path a probe row actually used (`cookie_exchange` = the session-to-bearer exchange). */
export type ProbeAuthUsed = AuthMode | "cookie_exchange";

/** Stable stop/warning codes of a live sync run. Never raw upstream text. */
export const LIVE_SYNC_ISSUE_CODES = [
  "token_expired",
  "blocked_cloudflare",
  "permission_denied",
  "rate_limited",
  "transport_error",
  "upstream_error",
  "upstream_changed",
  "coverage_unverified",
  "budget_exhausted",
  "busy",
  "import_failed",
  "pipeline_failed",
  "not_configured",
  "credential_echo",
] as const;
export type LiveSyncIssueCode = (typeof LIVE_SYNC_ISSUE_CODES)[number];

/** Probe operation keys, in the order the verification matrix shows them. */
export const PROBE_OPERATIONS = [
  "session_exchange",
  "list_conversations",
  "get_conversation",
  "list_projects",
  "list_project_conversations",
  "list_archived_conversations",
] as const;
export type ProbeOperation = (typeof PROBE_OPERATIONS)[number];

export type LiveSyncRunStatus = "succeeded" | "partial" | "failed" | "busy";

export interface LiveSyncIssue {
  code: LiveSyncIssueCode;
  operation: ProbeOperation | string | null;
  http_status: number | null;
}

export interface RunSummary {
  started_at: string;
  finished_at: string | null;
  status: LiveSyncRunStatus;
  inventory_complete: boolean;
  requests: number;
  conversations_seen: number;
  details_fetched: number;
  projects_seen: number;
  import_id: string | null;
  snapshot_id: string | null;
  issue: LiveSyncIssue | null;
  /** Detail rows the writer accepted in committed batches (optional: older summaries omit it or send null). */
  conversations_imported?: number | null;
}

/** Step of an active live run; the local pipeline after it is reported by the job, not here. */
export type LiveSyncStage = "list" | "fetch" | "import" | "verify";

/**
 * The live read/import/verification step in progress, whoever started it (Sync now, the scheduler or the CLI).
 * Counts only; never titles, chat ids or upstream text.
 */
export interface LiveSyncProgress {
  /** Opaque run id; not a job or import id. */
  run_id: string;
  /** `null` for a CLI run. */
  job_id: string | null;
  job_kind: "chatgpt_sync" | "sync" | null;
  started_at: string;
  /** UTC heartbeat. */
  updated_at: string;
  stage: LiveSyncStage;
  /** Distinct ids from accepted listing items. */
  conversations_seen: number;
  /** `null` while listing (unknown); `0` is a known empty queue. */
  details_total: number | null;
  /** Validated details, including staged ones not committed yet. */
  details_fetched: number;
  /** Detail rows in committed batches. */
  conversations_imported: number;
  /** Increments once per committed write batch. */
  batches_committed: number;
  /**
   * Distinct accepted conversations given a provisional classification in this run, from 0 (optional: older
   * servers omit it and classify only after the last batch).
   */
  conversations_classified?: number;
  requests: number;
  /** `null` until the first batch commits. */
  import_id: string | null;
}

/** The next eligible automatic live attempt (not an inbox-only tick). */
export interface LiveSyncNextRun {
  at: string;
  reason: NextRunReason;
}

export interface ProbeRow {
  operation: ProbeOperation;
  /** `null`: not attempted (see `reason`, e.g. `no_sample`, `disabled`, `stopped`). */
  ok: boolean | null;
  http_status: number | null;
  auth_mode_used: ProbeAuthUsed | null;
  /** `null`: no schema check ran. */
  schema_ok: boolean | null;
  reason: string | null;
}

export interface ProbeReport {
  checked_at: string;
  auth_mode: AuthMode;
  rows: ProbeRow[];
}

export interface LiveSyncStatus {
  enabled: boolean;
  /** The current auth mode has provisioned credentials (not that they work). */
  configured: boolean;
  auth_mode: AuthMode;
  /** Auth modes that have credentials to probe. */
  probe_modes: AuthMode[];
  last_run: RunSummary | null;
  /** End of a known ChatGPT cooldown (UTC); both POSTs return 429 until then. */
  retry_at: string | null;
  last_probe: Record<AuthMode, ProbeReport | null>;
  /** Scheduled runs are paused after an auth / access / schema failure until an explicit Sync now (optional: older servers omit it). */
  paused?: boolean;
  /** The live run in progress, or `null` when none is (optional: older servers omit it). */
  running?: LiveSyncProgress | null;
  /** `null`: no automatic live start (paused, off, not configured). Optional: older servers omit it. */
  next_run?: LiveSyncNextRun | null;
  /** Selected details not yet attempted, from the latest checkpoint; `null` is unknown, `0` a known empty backlog. Optional. */
  backlog?: number | null;
  /** Opaque token that changes whenever classification publishes results, CLI runs included. Optional. */
  classification_revision?: string | null;
}

/** `GET /api/jobs/{id}` result of a `chatgpt_sync` job. */
export interface LiveSyncJobResult {
  live_sync: RunSummary;
}

/** `GET /api/jobs/{id}` result of a `chatgpt_probe` job. */
export interface ProbeJobResult {
  probe: ProbeReport;
}

export interface HistogramBin {
  lo: number;
  hi: number;
  count: number;
}

export interface Stats {
  projects_total: number;
  projects_named: number;
  projects_unnamed: number;
  projects_empty: number;
  conversations_total: number;
  assigned: number;
  unassigned: number;
  membership_unknown: number;
  analyzed: number;
  classified: number;
  unclassified: number;
  decisions: Partial<Record<Decision, number>>;
  rename_proposals: number;
  overlaps: number;
  review_open: number;
  plan: { pending: number; marked_applied: number; verified: number };
  operations_failed: number;
  labels: number;
  languages: Partial<Record<Language, number>>;
  confidence_histogram: { basis: ConfidenceBasis; bins: HistogramBin[] };
  last_evaluation: { created_at: string; metrics: Partial<EvalMetrics>; gate_passed: boolean } | null;
}

// ------------------------------------------------------------------ jobs & imports

export type JobStatus = "queued" | "running" | "succeeded" | "failed";

export interface Job {
  id: string;
  /** `import`, `pipeline`, `sync`, `evaluate`, `chatgpt_sync`, `chatgpt_probe`. */
  kind: string;
  status: JobStatus;
  stage: string | null;
  progress: number;
  message: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  result: unknown;
}

export interface JobRef {
  job_id: string;
}

export interface ImportRow {
  id: string;
  source_name: string;
  imported_at: string;
  status: string;
  snapshot_id: string | null;
  stats: Record<string, number> | null;
  missing_fields: Record<string, number> | null;
  error: string | null;
}

export interface ProjectMetadataEntry {
  id?: string;
  url?: string;
  name?: string;
  instructions?: string;
  sharing_status?: SharingStatus;
}

export interface ProjectMetadataResult {
  updated: number;
  created: number;
  errors: Array<string | Record<string, unknown>>;
}

export const PIPELINE_STAGES = ["analyze", "embed", "profile", "name", "overlap", "classify", "plan"] as const;
export type PipelineStage = (typeof PIPELINE_STAGES)[number];

export interface PipelineRunRequest {
  stages?: PipelineStage[];
  only_changed?: boolean;
}

// ------------------------------------------------------------------ projects

export interface ProjectRow {
  id: string;
  current_name: string;
  name_known: boolean;
  suggested_name: string | null;
  conversation_count: number;
  profile_confidence: number | null;
  profile_version: number;
  is_empty: boolean;
  is_ambiguous: boolean;
  sharing_status: SharingStatus;
  purpose: string | null;
  primary_topics: string[];
  aliases: string[];
  deep_link: string | null;
}

export interface ProjectProfile {
  project_id: string;
  current_name: string;
  name_known: boolean;
  suggested_name: string | null;
  purpose: string | null;
  primary_topics: string[];
  excluded_topics: string[];
  unique_entities: string[];
  aliases: string[];
  representative_conversation_ids: string[];
  outlier_conversation_ids: string[];
  conversation_count: number;
  is_empty: boolean;
  is_ambiguous: boolean;
  profile_confidence: number;
  profile_version: number;
  snapshot_id: string | null;
  method: "heuristic" | "llm" | string;
}

export type NameProposalStatus = "keep" | "review" | "auto_eligible" | "approved" | "rejected" | "applied";

export interface NameProposal {
  project_id: string;
  current_name: string;
  proposed_name: string | null;
  confidence: number;
  calibrated_confidence: number | null;
  evidence: string[];
  rationale: string;
  status: NameProposalStatus | string;
  blocked_reasons: string[];
}

export interface NameRow extends NameProposal {
  project_name: string;
  conversation_count: number;
}

export type OverlapRelation = "duplicate" | "parent_child" | "overlapping" | "distinct";

export interface Overlap {
  id?: string;
  project_a: string;
  project_b: string;
  project_a_name: string;
  project_b_name: string;
  similarity: number;
  relation: OverlapRelation | string;
  suggestion: string;
  evidence: Record<string, unknown>;
}

export interface ProjectAlias {
  alias: string;
  source: string;
}

export interface ProjectDetail {
  project: ProjectRow;
  profile: ProjectProfile | null;
  aliases: ProjectAlias[];
  representative: ConvRow[];
  outliers: ConvRow[];
  name_proposal: NameProposal | null;
  overlaps: Overlap[];
}

export interface ProjectPatch {
  name?: string;
  instructions?: string;
  sharing_status?: SharingStatus;
}

// ------------------------------------------------------------------ conversations

export type ConfidenceBasis = "calibrated" | "raw";

export interface ConvRow {
  id: string;
  title: string | null;
  current_project_id: string | null;
  current_project_name: string | null;
  language: Language | null;
  created_at: string | null;
  updated_at: string | null;
  message_count: number;
  decision: Decision | null;
  target_project_id: string | null;
  target_project_name: string | null;
  confidence: number | null;
  raw_score: number | null;
  verification_status: VerificationStatus | null;
  deep_link: string | null;
  /** The latest result is a live sync preview the final pass will replace. Absent (older servers) means `false`. */
  provisional?: boolean;
}

export interface ConvDetail extends ConvRow {
  summary: string | null;
  primary_intent: string | null;
  topics: string[];
  entities: string[];
  branch_count: number;
  is_archived: boolean | null;
  membership_known: boolean;
  content_hash: string;
}

export interface Msg {
  id: string;
  role: "user" | "assistant" | "system" | "tool" | string;
  text: string;
  created_at: string | null;
  position: number | null;
  content_type: string | null;
}

export interface Candidate {
  project_id: string;
  project_name: string | null;
  retrieval_score: number;
  features: Record<string, number>;
  llm_probability: number | null;
  combined_score: number;
  is_current: boolean;
}

export interface Evidence {
  message_id: string;
  reason: string;
}

export interface ClassificationResult {
  id: string | null;
  conversation_id: string;
  current_project_id: string | null;
  current_project_name: string | null;
  target_project_id: string | null;
  target_project_name: string | null;
  raw_score: number | null;
  calibrated_confidence: number | null;
  confidence_basis: ConfidenceBasis;
  runner_up_project_id: string | null;
  runner_up_project_name: string | null;
  runner_up_confidence: number | null;
  candidates: Candidate[];
  verification_status: VerificationStatus;
  verifier_notes: string;
  evidence: Evidence[];
  contradictions: string[];
  reasoning_summary: string;
  decision: Decision;
  decision_reasons: string[];
  profile_version: number | null;
  model_version: string;
  calibrator_id: string | null;
  content_hash: string;
  created_at?: string | null;
  /** A live sync preview; a superseded one in history keeps the flag. Absent (older servers) means `false`. */
  provisional?: boolean;
}

export interface ConversationDetailResponse {
  conversation: ConvDetail;
  messages: Msg[];
  result: ClassificationResult | null;
  history: ClassificationResult[];
}

export type ConversationSort = "updated_desc" | "confidence_desc" | "title";

export interface ConversationQuery {
  q?: string;
  /** A project id, or "none" for unassigned conversations. */
  project_id?: string;
  decision?: Decision;
  language?: Language;
  limit?: number;
  offset?: number;
  sort?: ConversationSort;
}

export interface SearchItem extends ConvRow {
  score: number;
}

// ------------------------------------------------------------------ review

export interface ReviewItem {
  conversation: ConvRow & { summary: string | null };
  result: ClassificationResult;
  preview: Msg[];
}

export type ReviewAction = "accept" | "choose" | "no_match" | "skip";

export interface ReviewRequest {
  action: ReviewAction;
  project_id?: string;
  note?: string;
  /** The result the reviewer saw. The server answers 409 when it is no longer current, so a replacement is never decided blind. */
  result_id?: string;
}

export interface ReviewResponse {
  ok: boolean;
  label_id: string | null;
  next_conversation_id: string | null;
}

// ------------------------------------------------------------------ plans, operations, audit

export type PlanItemStatus =
  | "pending"
  | "marked_applied"
  | "verified"
  | "skipped"
  | "failed"
  | "stale"
  | "superseded";

export interface PlanSummary {
  id: string;
  created_at: string;
  mode: Mode;
  status: string;
  summary: Record<string, number> | null;
}

export interface PlanItemRow {
  id: string;
  plan_id?: string;
  seq?: number;
  kind: "move" | "rename" | string;
  entity_id: string;
  entity_title: string | null;
  from_value: string | null;
  to_value: string | null;
  from_name: string | null;
  to_name: string | null;
  confidence: number | null;
  reason: string;
  evidence: unknown[];
  idempotency_key: string;
  deep_link: string | null;
  project_deep_link: string | null;
  status: PlanItemStatus | string;
  marked_at?: string | null;
  verified_at?: string | null;
}

export interface PlanDetail {
  plan: PlanSummary;
  items: PlanItemRow[];
}

export type PlanExportFormat = "json" | "md" | "csv";

export interface Operation {
  id: string;
  idempotency_key: string;
  plan_item_id: string | null;
  operation_type: string;
  entity_id: string;
  adapter: string;
  previous_state: unknown;
  new_state: unknown;
  status: string;
  rollback_status: string | null;
  error: string | null;
  created_at: string;
  executed_at: string | null;
  verified_at: string | null;
}

export interface AuditEntry {
  id: number | string;
  ts: string;
  actor: string;
  action: string;
  entity_type: string | null;
  entity_id: string | null;
  details: unknown;
}

// ------------------------------------------------------------------ calibration

export interface LanguageMetrics {
  n?: number;
  precision_auto?: number | null;
  coverage?: number | null;
  ece?: number | null;
  top1?: number | null;
  [key: string]: number | null | undefined;
}

export interface EvalMetrics {
  n: number;
  precision_auto: number | null;
  precision_auto_ci: [number, number] | null;
  coverage: number | null;
  ece: number | null;
  brier: number | null;
  top1: number | null;
  top3: number | null;
  top5: number | null;
  abstention_rate: number | null;
  false_positive_rate: number | null;
  by_language: Partial<Record<Language, LanguageMetrics>>;
  per_project: Record<string, { tp: number; fp: number; fn: number }>;
}

export interface ReliabilityBin {
  lo: number;
  hi: number;
  mean_confidence: number | null;
  accuracy: number | null;
  count: number;
}

export interface EvalRun {
  id: string;
  created_at: string;
  dataset: string;
  split: { train: number; calibration: number; test: number } | null;
  metrics: EvalMetrics;
  reliability: ReliabilityBin[];
  gate_passed: boolean;
  gate_reasons: string[];
}

export interface CalibrationResponse {
  gate: GateStatus;
  labels: { total: number; by_source: Record<string, number>; heldout_needed: number };
  active_calibrator: { id: string; method: string; trained_on: number; created_at: string } | null;
  last_run: EvalRun | null;
  runs: EvalRun[];
}

export interface LabelImportResult {
  imported: number;
  skipped: number;
  errors: Array<string | Record<string, unknown>>;
}

// ------------------------------------------------------------------ settings

export interface ClassificationSettings {
  auto_move_threshold: number;
  review_threshold: number;
  minimum_candidate_margin: number;
  independent_verification?: boolean;
  allow_no_match?: boolean;
  top_k_candidates?: number;
}

/** Effective `organizer` config (no secrets) plus the user overrides. Unknown sections are shown generically. */
export interface SettingsResponse {
  classification: ClassificationSettings;
  sync: { incremental?: boolean; interval_minutes: number };
  overrides: Record<string, unknown>;
  [section: string]: unknown;
}

export interface SettingsUpdate {
  classification?: Partial<Pick<ClassificationSettings, "review_threshold" | "minimum_candidate_margin" | "auto_move_threshold">>;
  sync?: { interval_minutes?: number };
}

/** The hard minimum for automatic moves (spec §7). The backend rejects anything lower. */
export const AUTO_MOVE_HARD_MINIMUM = 0.9;
