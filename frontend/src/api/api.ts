import type {
  AuditEntry,
  AuthMode,
  CalibrationResponse,
  ConversationDetailResponse,
  ConversationQuery,
  ConvRow,
  ImportRow,
  Job,
  JobRef,
  LabelImportResult,
  LiveSyncStatus,
  MeResponse,
  NameProposal,
  NameRow,
  Operation,
  Overlap,
  Paginated,
  PipelineRunRequest,
  PlanDetail,
  PlanExportFormat,
  PlanItemRow,
  PlanItemStatus,
  PlanSummary,
  ProjectDetail,
  ProjectMetadataEntry,
  ProjectMetadataResult,
  ProjectPatch,
  ProjectRow,
  ReviewItem,
  ReviewRequest,
  ReviewResponse,
  SearchItem,
  SettingsResponse,
  SettingsUpdate,
  Stats,
  Status,
} from "./types";

export type UploadProgress = (fraction: number) => void;

export interface DownloadedFile {
  blob: Blob;
  filename: string;
}

/**
 * Everything the UI can ask the backend. Implemented by the HTTP client (client.ts) and the
 * in-memory mock (mock.ts). Every method rejects with `ApiError`.
 */
export interface Api {
  // auth & status
  login(username: string, password: string): Promise<MeResponse>;
  logout(): Promise<{ ok: boolean }>;
  me(): Promise<MeResponse>;
  status(): Promise<Status>;
  stats(): Promise<Stats>;

  // imports & jobs
  uploadImport(file: File, opts?: { pipeline?: boolean; onProgress?: UploadProgress; signal?: AbortSignal }): Promise<JobRef>;
  listImports(): Promise<ImportRow[]>;
  submitProjectMetadata(entries: ProjectMetadataEntry[]): Promise<ProjectMetadataResult>;
  runPipeline(req?: PipelineRunRequest): Promise<JobRef>;
  listJobs(limit?: number): Promise<Job[]>;
  getJob(id: string): Promise<Job>;

  // live sync (read-only ChatGPT reader; 409 when unavailable, 429 with Retry-After during a cooldown)
  liveSyncStatus(): Promise<LiveSyncStatus>;
  startLiveSync(): Promise<JobRef>;
  startLiveSyncProbe(authMode: AuthMode): Promise<JobRef>;

  // projects
  listProjects(): Promise<ProjectRow[]>;
  getProject(id: string): Promise<ProjectDetail>;
  patchProject(id: string, patch: ProjectPatch): Promise<ProjectRow>;

  // conversations & search
  listConversations(q?: ConversationQuery): Promise<Paginated<ConvRow>>;
  getConversation(id: string): Promise<ConversationDetailResponse>;
  search(q: string, limit?: number): Promise<{ items: SearchItem[] }>;

  // names, overlaps, review
  listNames(): Promise<NameRow[]>;
  decideName(projectId: string, action: "approve" | "reject", name?: string): Promise<NameProposal>;
  listOverlaps(): Promise<Overlap[]>;
  listReview(limit?: number, offset?: number): Promise<Paginated<ReviewItem>>;
  submitReview(conversationId: string, req: ReviewRequest): Promise<ReviewResponse>;

  // plans, operations, audit
  createPlan(): Promise<{ plan_id: string }>;
  listPlans(): Promise<PlanSummary[]>;
  getPlan(id: string): Promise<PlanDetail>;
  markPlanItem(planId: string, itemId: string, status: Extract<PlanItemStatus, "marked_applied" | "skipped" | "pending">): Promise<PlanItemRow>;
  exportPlan(planId: string, format: PlanExportFormat): Promise<DownloadedFile>;
  applyPlan(planId: string): Promise<unknown>;
  listOperations(limit?: number, offset?: number): Promise<Paginated<Operation>>;
  rollbackOperation(id: string): Promise<Operation>;
  listAudit(q?: { limit?: number; offset?: number; action?: string }): Promise<Paginated<AuditEntry>>;

  // calibration
  getCalibration(): Promise<CalibrationResponse>;
  runCalibration(dataset?: string): Promise<JobRef>;
  importLabels(file: File): Promise<LabelImportResult>;

  // settings
  getSettings(): Promise<SettingsResponse>;
  updateSettings(update: SettingsUpdate): Promise<SettingsResponse>;
}
