/**
 * In-memory mock of the backend (docs/API.md) with SYNTHETIC Hebrew/English data.
 * Enabled with VITE_MOCK=1 (`npm run dev:mock`) and used by the tests. Stateful: review decisions, plan marks,
 * renames and settings changes are reflected in later reads (and in /stats), like the real backend.
 */
import { binConfidences } from "@/lib/histogram";

import type { Api, DownloadedFile } from "./api";
import { ApiError } from "./errors";
import {
  PROJECT_IDS,
  type ProjectKey,
  SEED_CONVERSATIONS,
  SEED_NAME_PROPOSALS,
  SEED_OVERLAPS,
  SEED_PROJECTS,
  type SeedConversation,
} from "./mock-data";
import type {
  AuditEntry,
  AuthMode,
  CalibrationResponse,
  Candidate,
  ClassificationResult,
  ConvDetail,
  ConvRow,
  Decision,
  EvalRun,
  ImportRow,
  Job,
  LiveSyncIssue,
  LiveSyncNextRun,
  LiveSyncProgress,
  LiveSyncStage,
  LiveSyncStatus,
  Mode,
  Msg,
  NameRow,
  Operation,
  Overlap,
  PlanDetail,
  PlanItemRow,
  PlanSummary,
  ProbeOperation,
  ProbeReport,
  ProbeRow,
  ProjectDetail,
  ProjectRow,
  ReviewItem,
  RunSummary,
  SettingsResponse,
  SharingStatus,
  Stats,
  Status,
} from "./types";
import { AUTH_MODES, AUTO_MOVE_HARD_MINIMUM, DECISIONS, NO_MATCH, PROBE_OPERATIONS } from "./types";

export interface MockOptions {
  /** Artificial latency per call in ms (0 in tests). */
  latencyMs?: number;
  mode?: Mode;
  loggedIn?: boolean;
  llmConfigured?: boolean;
  /** Fixed "now" for deterministic timestamps. */
  now?: number;
  /** Duration of a simulated job in ms. */
  jobDurationMs?: number;
  /** Live sync state to start from. Default `partial`. */
  liveSync?: LiveSyncScenario;
}

/**
 * Synthetic live sync states. `off`: disabled and no credential; `off_configured`: disabled, but a credential is
 * provisioned so the probe works; the rest are enabled. The scenario also decides how the next sync/probe ends.
 * `rate_limited_partial`: the last run stopped on a 429 after batches had landed. `running_scheduled` and
 * `running_cli`: a run this browser did not start (hourly `sync` job, or `organizer sync` with no job) is already
 * under way; reading the status alone advances it.
 */
export const LIVE_SYNC_SCENARIOS = [
  "off",
  "off_configured",
  "never_run",
  "succeeded",
  "partial",
  "token_expired",
  "blocked_cloudflare",
  "rate_limited",
  "rate_limited_partial",
  "running_scheduled",
  "running_cli",
] as const;
export type LiveSyncScenario = (typeof LIVE_SYNC_SCENARIOS)[number];

type ProbeVariant = "ok" | "token_expired" | "blocked_cloudflare";

function probeReport(mode: AuthMode, checkedAt: string, variant: ProbeVariant): ProbeReport {
  const used = mode === "bearer_only" ? "bearer_only" : "session_context";
  const row = (operation: ProbeOperation, ok: boolean | null, http: number | null, schema: boolean | null, reason: string | null): ProbeRow => ({
    operation,
    ok,
    http_status: http,
    auth_mode_used: ok === null ? null : operation === "session_exchange" ? "cookie_exchange" : used,
    schema_ok: schema,
    reason,
  });
  const exchange = mode === "session_context" ? row("session_exchange", true, 200, true, null) : row("session_exchange", null, null, null, "not_needed");
  if (variant !== "ok") {
    const http = variant === "token_expired" ? 401 : 403;
    return {
      checked_at: checkedAt,
      auth_mode: mode,
      rows: [
        exchange,
        row("list_conversations", false, http, null, variant),
        ...PROBE_OPERATIONS.slice(2).map((op) => row(op, null, null, null, "stopped")),
      ],
    };
  }
  return {
    checked_at: checkedAt,
    auth_mode: mode,
    rows: [
      exchange,
      row("list_conversations", true, 200, true, null),
      row("get_conversation", true, 200, true, null),
      mode === "session_context" ? row("list_projects", false, 404, null, "unsupported") : row("list_projects", true, 200, true, null),
      row("list_project_conversations", null, null, null, "no_sample"),
      row("list_archived_conversations", true, 200, mode === "bearer_only" ? true : null, null),
    ],
  };
}

const FEATURE_KEYS = [
  "semantic_alignment",
  "intent_alignment",
  "llm_classification",
  "representative_similarity",
  "unique_entities",
  "title_similarity",
] as const;

/** Pipeline stages a live sync job reports after its live step. */
const LIVE_PIPELINE_STAGES = ["analyze", "embed", "profile", "name", "overlap", "classify"];

const JOB_STAGES: Record<string, string[]> = {
  import: ["upload", "parse", "import", "analyze", "embed", "profile", "name", "overlap", "classify", "plan"],
  pipeline: ["analyze", "embed", "profile", "name", "overlap", "classify", "plan"],
  evaluate: ["split", "fit", "evaluate", "gate"],
  chatgpt_sync: ["list", "fetch", "import", "verify", ...LIVE_PIPELINE_STAGES],
  sync: ["inbox", "list", "fetch", "import", "verify", ...LIVE_PIPELINE_STAGES],
  chatgpt_probe: ["probe"],
};

/** Details per committed batch in the mock (the real default is 50), so a short run shows several batches. */
const MOCK_BATCH_SIZE = 3;
/** New and changed conversations each mock run reads in full: 8 details, so batches of 3, 3 and a tail of 2. */
const LIVE_NEW = 5;
const LIVE_CHANGED = 3;
/** The live step's share of a job's duration; the pipeline follows it (Sync now, scheduled sync with its inbox first). */
const LIVE_SPAN: Record<string, readonly [number, number]> = { chatgpt_sync: [0.1, 0.65], sync: [0.15, 0.7] };
/** Phase ends as fractions of the live step: listing, then details, then the tail flush and finalize, then verification. */
const LIST_END = 0.2;
const FETCH_END = 0.85;
const IMPORT_END = 0.93;
/** How long after its commit a batch's provisional previews land, as a fraction of the live step (the helper thread's lag). */
const PREVIEW_LAG = 0.05;
/** Selected details left over after the seeded rate-limited partial run. */
const SEEDED_BACKLOG = 42;
/** A catch-up runs this long after the cooldown ends (the real scheduler adds 30–120 s of jitter). */
const CATCH_UP_JITTER_MS = 90_000;

interface MockConversation {
  seed: SeedConversation;
  projectId: string | null;
  createdAt: string;
  updatedAt: string;
  result: ClassificationResult | null;
  /** Earlier results, newest first; a superseded preview keeps its provisional flag. */
  history: ClassificationResult[];
  reviewed: boolean;
}

interface MockProject {
  id: string;
  name: string | null;
  sharing: SharingStatus;
  aliases: Array<{ alias: string; source: string }>;
  instructions: string | null;
}

interface MockJob extends Job {
  durationMs: number;
}

/** A detail the live run reads: a new conversation to add, or an existing one whose update it brings. */
interface LiveDetail {
  id: string;
  fresh: MockConversation | null;
}

/** One live run, advanced lazily from the clock by every job or status read. */
interface MockLiveRun {
  runId: string;
  job: MockJob | null;
  jobKind: LiveSyncProgress["job_kind"];
  startedAt: string;
  liveStart: number;
  liveMs: number;
  listRequests: number;
  seenTotal: number;
  queue: LiveDetail[];
  stage: LiveSyncStage;
  seen: number;
  fetched: number;
  requests: number;
  committed: number;
  batches: number;
  /** Committed count after each batch, in order, for the previews that follow each commit. */
  batchEnds: number[];
  /** Batches whose previews have landed. */
  previewed: number;
  /** Distinct conversations given a provisional result in this run. */
  classified: number;
  importId: string | null;
  ended: boolean;
  /** A hard stop at the end of the listing (no detail read, nothing imported). */
  stop: LiveSyncIssue | null;
  /** This run's own summary once it ended; its job's result carries it, whatever `last_run` holds by then. */
  summary: RunSummary | null;
}

function hashString(s: string): number {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return (h >>> 0) / 4294967295;
}

const round2 = (n: number) => Math.round(n * 100) / 100;
const clamp01 = (n: number) => Math.min(1, Math.max(0, n));

export function createMockApi(options: MockOptions = {}): Api {
  const latency = options.latencyMs ?? 0;
  const now = options.now ?? Date.now();
  const jobDuration = options.jobDurationMs ?? 9000;
  const iso = (msAgo: number) => new Date(now - msAgo).toISOString();
  const DAY = 24 * 3600 * 1000;

  let loggedIn = options.loggedIn ?? true;
  const mode: Mode = options.mode ?? "dry_run";
  const llmConfigured = options.llmConfigured ?? false;

  // ------------------------------------------------------------------ state
  const projects = new Map<string, MockProject>();
  for (const p of Object.values(SEED_PROJECTS)) {
    projects.set(p.id, {
      id: p.id,
      name: p.name,
      sharing: p.sharing,
      aliases: (p.aliases ?? []).map((alias) => ({ alias, source: "profile" })),
      instructions: null,
    });
  }

  const projectName = (id: string | null): string | null => {
    if (!id || id === NO_MATCH) return null;
    const p = projects.get(id);
    if (!p) return null;
    return p.name ?? `Project ${id.slice(4, 12)}`;
  };

  const keyToId = (k: string | null): string | null => (k ? PROJECT_IDS[k as ProjectKey] : null);

  function buildCandidates(c: SeedConversation, currentId: string | null): Candidate[] {
    const r = c.result;
    if (!r) return [];
    const ids: Array<string> = [];
    const push = (id: string | null) => {
      if (id && !ids.includes(id)) ids.push(id);
    };
    push(keyToId(r.target));
    push(keyToId(r.runnerUp));
    push(currentId);
    const extra = Object.values(PROJECT_IDS).filter((id) => !ids.includes(id) && id !== PROJECT_IDS.emp);
    push(extra[Math.floor(hashString(c.id) * extra.length)] ?? null);
    push(NO_MATCH);
    return ids.map((pid, i) => {
      const isTarget = pid === keyToId(r.target) || (r.target === null && pid === NO_MATCH);
      const isRunner = pid === keyToId(r.runnerUp);
      const base = isTarget ? r.raw : isRunner ? r.runnerRaw : pid === NO_MATCH ? 0.1 + hashString(c.id + "nm") * 0.15 : 0.05 + hashString(pid + c.id) * 0.2;
      const features: Record<string, number> = {};
      for (const f of FEATURE_KEYS) features[f] = round2(clamp01(base + (hashString(f + pid + c.id) - 0.5) * 0.25));
      return {
        project_id: pid,
        project_name: pid === NO_MATCH ? null : projectName(pid),
        retrieval_score: round2(clamp01(base + (hashString(`r${i}${c.id}`) - 0.5) * 0.1)),
        features,
        llm_probability: llmConfigured ? round2(base) : null,
        combined_score: round2(base),
        is_current: pid === currentId,
      };
    }).sort((a, b) => b.combined_score - a.combined_score);
  }

  function buildResult(c: SeedConversation, currentId: string | null): ClassificationResult | null {
    const r = c.result;
    if (!r) return null;
    const target = keyToId(r.target);
    const runner = keyToId(r.runnerUp);
    return {
      id: `res-${c.id.slice(-6)}`,
      conversation_id: c.id,
      current_project_id: currentId,
      current_project_name: projectName(currentId),
      target_project_id: target,
      target_project_name: projectName(target),
      raw_score: r.raw,
      calibrated_confidence: null,
      confidence_basis: "raw",
      runner_up_project_id: runner,
      runner_up_project_name: projectName(runner),
      runner_up_confidence: r.runnerRaw,
      candidates: buildCandidates(c, currentId),
      verification_status: r.verification,
      verifier_notes: r.verifierNotes ?? (llmConfigured ? "" : "offline heuristic mode: verification skipped"),
      evidence: r.evidence.map((e) => ({ message_id: `${c.id}-m${e.msg}`, reason: e.reason })),
      contradictions: r.contradictions ?? [],
      reasoning_summary: r.reasoning,
      decision: r.decision,
      decision_reasons: r.reasons,
      profile_version: target ? (Object.values(SEED_PROJECTS).find((p) => p.id === target)?.version ?? null) : null,
      model_version: llmConfigured ? "openai/gpt-4.1-mini" : "heuristic-v1",
      calibrator_id: null,
      content_hash: `sha256:${Math.floor(hashString(c.id) * 1e12).toString(16)}`,
      created_at: iso(c.daysAgo * DAY - 3600_000),
      provisional: false,
    };
  }

  /** A live sync preview: heuristic, unverified, a little less sure than the final pass, under its own result id. */
  function buildPreview(c: SeedConversation, currentId: string | null): ClassificationResult | null {
    const r = buildResult(c, currentId);
    if (!r) return null;
    return {
      ...r,
      id: `prv-${c.id.slice(-6)}`,
      raw_score: r.raw_score === null ? null : round2(r.raw_score * 0.92),
      verification_status: "SKIPPED",
      verifier_notes: "provisional preview: verification runs in the final pass",
      model_version: "heuristic-v1",
      created_at: new Date().toISOString(),
      provisional: true,
    };
  }

  const conversations = new Map<string, MockConversation>();
  for (const c of SEED_CONVERSATIONS) {
    const pid = keyToId(c.project);
    conversations.set(c.id, {
      seed: c,
      projectId: pid,
      createdAt: iso((c.daysAgo + 2) * DAY),
      updatedAt: iso(c.daysAgo * DAY),
      result: buildResult(c, pid),
      history: [],
      reviewed: false,
    });
  }
  /** Changes whenever classification publishes results (previews or a final pass); the status carries it. */
  let classificationRevision = 1;

  const nameProposals = new Map<string, NameRow>();
  for (const n of SEED_NAME_PROPOSALS) {
    const id = PROJECT_IDS[n.project];
    nameProposals.set(id, {
      project_id: id,
      current_name: projectName(id) ?? id,
      proposed_name: n.proposed,
      confidence: n.confidence,
      calibrated_confidence: null,
      evidence: n.evidence,
      rationale: n.rationale,
      status: n.status,
      blocked_reasons: n.blocked,
      project_name: projectName(id) ?? id,
      conversation_count: 0,
    });
  }

  const overlaps: Overlap[] = SEED_OVERLAPS.map((o, i) => ({
    id: `ov-${i + 1}`,
    project_a: PROJECT_IDS[o.a],
    project_b: PROJECT_IDS[o.b],
    project_a_name: "",
    project_b_name: "",
    similarity: o.similarity,
    relation: o.relation,
    suggestion: o.suggestion,
    evidence: { shared_topics: o.a === "fin" ? ["budget", "משכנתא"] : ["running"] },
  }));

  const audit: AuditEntry[] = [];
  let auditSeq = 0;
  const log = (actor: string, action: string, entity_type: string | null, entity_id: string | null, details: unknown, msAgo = 0) => {
    auditSeq += 1;
    audit.unshift({ id: auditSeq, ts: iso(msAgo), actor, action, entity_type, entity_id, details });
  };

  const imports: ImportRow[] = [
    {
      id: "imp-0002",
      source_name: "chatgpt-export-2026-11.zip",
      imported_at: iso(2 * DAY),
      status: "succeeded",
      snapshot_id: "snap-0002",
      stats: { conversations_new: 4, conversations_changed: 2, conversations_unchanged: 16, conversations_missing: 0, projects_new: 1, projects_total: 7 },
      missing_fields: { "project.name": 7, "project.instructions": 7, "project.sharing_status": 7 },
      error: null,
    },
    {
      id: "imp-0001",
      source_name: "chatgpt-export-2026-10.zip",
      imported_at: iso(33 * DAY),
      status: "succeeded",
      snapshot_id: "snap-0001",
      stats: { conversations_new: 18, conversations_changed: 0, conversations_unchanged: 0, conversations_missing: 0, projects_new: 6, projects_total: 6 },
      missing_fields: { "project.name": 6, "project.instructions": 6, "project.sharing_status": 6 },
      error: null,
    },
  ];

  const jobs: MockJob[] = [
    {
      id: "job-0002",
      kind: "import",
      status: "succeeded",
      stage: "plan",
      progress: 1,
      message: "Imported 22 conversations; pipeline finished",
      created_at: iso(2 * DAY),
      started_at: iso(2 * DAY),
      finished_at: iso(2 * DAY - 95_000),
      error: null,
      result: { import_id: "imp-0002" },
      durationMs: 0,
    },
    {
      id: "job-0001",
      kind: "evaluate",
      status: "succeeded",
      stage: "gate",
      progress: 1,
      message: "Evaluation finished; gate closed",
      created_at: iso(5 * DAY),
      started_at: iso(5 * DAY),
      finished_at: iso(5 * DAY - 40_000),
      error: null,
      result: { evaluation_run_id: "eval-0002" },
      durationMs: 0,
    },
  ];
  let jobSeq = 2;
  /** Runs when a simulated job reaches its end; may turn it into a failure. */
  const jobFinishers = new Map<string, (j: MockJob) => void>();

  // Live sync: a read-only ChatGPT reader, off by default in the real backend.
  const scenario: LiveSyncScenario = options.liveSync ?? "partial";
  const enabledScenario = scenario !== "off" && scenario !== "off_configured";
  const runSummary = (startedMsAgo: number, status: RunSummary["status"], issue: LiveSyncIssue | null, landed: boolean): RunSummary => ({
    started_at: iso(startedMsAgo),
    finished_at: iso(startedMsAgo - 48_000),
    status,
    inventory_complete: status === "succeeded",
    requests: landed ? 31 : 1,
    conversations_seen: landed ? conversations.size : 0,
    details_fetched: landed ? 4 : 0,
    projects_seen: landed ? projects.size : 0,
    import_id: landed ? "imp-0003" : null,
    snapshot_id: landed ? "snap-0003" : null,
    issue,
    conversations_imported: landed ? 4 : 0,
  });
  const coverageGap: LiveSyncIssue = { code: "coverage_unverified", operation: "list_archived_conversations", http_status: null };
  const seededRun: Partial<Record<LiveSyncScenario, RunSummary>> = {
    succeeded: runSummary(50 * 60_000, "succeeded", null, true),
    partial: runSummary(50 * 60_000, "partial", coverageGap, true),
    token_expired: runSummary(50 * 60_000, "failed", { code: "token_expired", operation: "list_conversations", http_status: 401 }, false),
    blocked_cloudflare: runSummary(50 * 60_000, "failed", { code: "blocked_cloudflare", operation: "list_conversations", http_status: 403 }, false),
    rate_limited: runSummary(3 * 60_000, "failed", { code: "rate_limited", operation: "list_conversations", http_status: 429 }, false),
    rate_limited_partial: runSummary(3 * 60_000, "partial", { code: "rate_limited", operation: "get_conversation", http_status: 429 }, true),
    running_scheduled: runSummary(70 * 60_000, "partial", coverageGap, true),
    running_cli: runSummary(70 * 60_000, "partial", coverageGap, true),
  };
  const seeded = seededRun[scenario];
  if (seeded?.import_id) {
    imports.unshift({
      id: seeded.import_id,
      source_name: "ChatGPT live sync",
      imported_at: seeded.finished_at ?? seeded.started_at,
      status: "succeeded",
      snapshot_id: seeded.snapshot_id,
      stats: { conversations_new: 0, conversations_changed: 1, conversations_unchanged: conversations.size - 1, conversations_missing: 0, projects_new: 0, projects_total: projects.size },
      missing_fields: {},
      error: null,
    });
  }
  const probeVariant: ProbeVariant = scenario === "token_expired" || scenario === "blocked_cloudflare" ? scenario : "ok";
  const liveSync: LiveSyncStatus = {
    enabled: enabledScenario,
    configured: scenario !== "off",
    auth_mode: "bearer_only",
    probe_modes: scenario === "off" ? [] : scenario === "partial" ? ["bearer_only", "session_context"] : ["bearer_only"],
    last_run: seeded ?? null,
    retry_at: scenario === "rate_limited" || scenario === "rate_limited_partial" ? iso(-12 * 60_000) : null,
    last_probe: {
      bearer_only: enabledScenario && scenario !== "never_run" ? probeReport("bearer_only", iso(26 * 3600_000), probeVariant) : null,
      session_context: null,
    },
    // Unknown before any listing and after a failed one; the seeded partial stop left work over; other landed runs read everything.
    backlog: scenario === "rate_limited_partial" ? SEEDED_BACKLOG : seeded?.import_id ? 0 : null,
  };
  /** The next hourly tick. */
  const intervalAt = new Date(now + 37 * 60_000).toISOString();
  /** A one-shot catch-up armed after a stop that left work over (here: the seeded 429s), due after the cooldown. */
  let catchUpAt: string | null = liveSync.retry_at ? new Date(Date.parse(liveSync.retry_at) + CATCH_UP_JITTER_MS).toISOString() : null;
  /** The next automatic live attempt: none while off, unconfigured or paused; a pending catch-up when it comes first. */
  const nextLiveRun = (): LiveSyncNextRun | null => {
    if (!liveSync.enabled || !liveSync.configured || liveSync.paused) return null;
    const catchUp = catchUpAt ? Date.parse(catchUpAt) : NaN;
    if (catchUp > Date.now() && catchUp < Date.parse(intervalAt)) return { at: catchUpAt as string, reason: "catch_up" };
    return { at: intervalAt, reason: "interval" };
  };

  /** The run that holds the (simulated) outbound lock; its progress is `running` in the status. */
  let currentRun: MockLiveRun | null = null;
  const runsByJob = new Map<string, MockLiveRun>();
  /** Sync jobs that found another run holding the lock: one short `list` stage, then `busy`. */
  const busyJobs = new Set<string>();
  /** The scheduler's last `sync` job, for /status `scheduler.last_run`. */
  let scheduledJob: MockJob | null = null;
  let liveSeq = 0;
  let freshSeq = 0;
  const liveTemplates = SEED_CONVERSATIONS.filter((c) => c.result);

  const coolingDown = () => Boolean(liveSync.retry_at && Date.parse(liveSync.retry_at) > Date.now());
  const refuseDuringCooldown = () => {
    if (!coolingDown() || !liveSync.retry_at) return;
    const seconds = Math.max(1, Math.ceil((Date.parse(liveSync.retry_at) - Date.now()) / 1000));
    throw new ApiError(429, "ChatGPT asked for a cooldown; try again later", { retryAfter: String(seconds) });
  };
  const liveSyncView = (): LiveSyncStatus => {
    settleLiveRun();
    return structuredClone({
      ...liveSync,
      retry_at: coolingDown() ? liveSync.retry_at : null,
      running: currentRun ? runProgress(currentRun) : null,
      next_run: nextLiveRun(),
      classification_revision: `rev-${classificationRevision}`,
    });
  };
  const activeJob = (kind: string) =>
    jobs.find((j) => {
      if (j.kind !== kind) return false;
      jobView(j); // settles a job whose time is up
      return j.status === "queued" || j.status === "running";
    });

  /** A synthetic new conversation, cloned from a seed with a fresh id; analysed only when the pipeline runs. */
  function freshConversation(): MockConversation {
    freshSeq += 1;
    const template = liveTemplates[(freshSeq - 1) % liveTemplates.length] as SeedConversation;
    const seed: SeedConversation = {
      ...template,
      id: `c0a1e2b3-${String(9000 + freshSeq)}-4f00-9a00-${String(freshSeq).padStart(12, "0")}`,
      title: `${template.title} (follow-up ${freshSeq})`,
      daysAgo: 0,
    };
    return { seed, projectId: keyToId(seed.project), createdAt: "", updatedAt: "", result: null, history: [], reviewed: false };
  }

  /** Start a live run now (or `agoMs` back), for a job (its live step sits inside it) or for the CLI (no job). */
  function createLiveRun(job: MockJob | null, agoMs = 0): MockLiveRun {
    const anchor = job ? Date.parse(job.created_at) : Date.now() - agoMs;
    const duration = job?.durationMs ?? jobDuration;
    const [from, to] = job ? (LIVE_SPAN[job.kind] ?? [0, 1]) : [0, 1];
    const fresh = Array.from({ length: LIVE_NEW }, freshConversation);
    const changed = [...conversations.values()].sort((a, b) => b.updatedAt.localeCompare(a.updatedAt)).slice(0, LIVE_CHANGED);
    const stop: LiveSyncIssue | null =
      scenario === "token_expired" || scenario === "blocked_cloudflare"
        ? { code: scenario, operation: "list_conversations", http_status: scenario === "token_expired" ? 401 : 403 }
        : null;
    liveSeq += 1;
    const liveStart = anchor + from * duration;
    return {
      runId: `live-${String(liveSeq).padStart(4, "0")}`,
      job,
      jobKind: job ? (job.kind as "chatgpt_sync" | "sync") : null,
      startedAt: new Date(liveStart).toISOString(),
      liveStart,
      liveMs: Math.max(1, (to - from) * duration),
      listRequests: 2 + projects.size,
      seenTotal: conversations.size + fresh.length,
      queue: [...fresh.map((c) => ({ id: c.seed.id, fresh: c })), ...changed.map((c) => ({ id: c.seed.id, fresh: null }))],
      stage: "list",
      seen: 0,
      fetched: 0,
      requests: 0,
      committed: 0,
      batches: 0,
      batchEnds: [],
      previewed: 0,
      classified: 0,
      importId: null,
      ended: false,
      stop,
      summary: null,
    };
  }

  /** Commit the next `n` details as one batch: they are visible in every list right away, unanalysed. */
  function commitBatch(run: MockLiveRun, n: number, at: string) {
    for (const d of run.queue.slice(run.committed, run.committed + n)) {
      if (d.fresh) conversations.set(d.id, { ...d.fresh, createdAt: at, updatedAt: at });
      else {
        const c = conversations.get(d.id);
        if (c) c.updatedAt = at;
      }
    }
    if (!run.importId) {
      run.importId = `imp-${String(imports.length + 1).padStart(4, "0")}`;
      imports.unshift({ id: run.importId, source_name: "ChatGPT live sync", imported_at: at, status: "running", snapshot_id: null, stats: null, missing_fields: {}, error: null });
    }
    run.committed += n;
    run.batches += 1;
    run.batchEnds.push(run.committed);
  }

  /** When batch `i`'s previews land: a fixed lag after the point its last detail was fetched, however late the read. */
  const previewAt = (run: MockLiveRun, i: number) =>
    LIST_END + ((run.batchEnds[i] ?? run.queue.length) / Math.max(1, run.queue.length)) * (FETCH_END - LIST_END) + PREVIEW_LAG;

  /**
   * Publish one committed batch's provisional results together. Only new conversations get one: a changed one with
   * the same content keeps its current final result.
   */
  function previewBatch(run: MockLiveRun, i: number) {
    const start = i === 0 ? 0 : (run.batchEnds[i - 1] ?? 0);
    let published = 0;
    for (const d of run.queue.slice(start, run.batchEnds[i])) {
      const c = d.fresh ? conversations.get(d.id) : undefined;
      if (!c || (c.result && !c.result.provisional)) continue;
      c.result = buildPreview(c.seed, c.projectId);
      published += 1;
    }
    run.classified += published;
    run.previewed = i + 1;
    if (published) classificationRevision += 1;
  }

  function liveSummary(run: MockLiveRun, at: string, status: RunSummary["status"], issue: LiveSyncIssue | null, snapshotId: string | null): RunSummary {
    return {
      started_at: run.startedAt,
      finished_at: at,
      status,
      inventory_complete: status === "succeeded",
      requests: run.requests,
      conversations_seen: run.seen,
      details_fetched: run.fetched,
      projects_seen: status === "failed" ? 0 : projects.size,
      import_id: run.importId,
      snapshot_id: snapshotId,
      issue,
      conversations_imported: run.committed,
    };
  }

  function endLiveRun(run: MockLiveRun, summary: RunSummary) {
    run.summary = summary;
    liveSync.last_run = summary;
    run.ended = true;
    if (currentRun === run) currentRun = null;
  }

  /** The single final snapshot: the import row becomes succeeded and the run summary is published. */
  function finalizeLiveRun(run: MockLiveRun, at: string) {
    const complete = scenario === "succeeded";
    const fresh = run.queue.filter((d) => d.fresh).length;
    const row = imports.find((r) => r.id === run.importId);
    const snapshotId = run.importId ? `snap-${run.importId.slice(4)}` : null;
    if (row) {
      row.status = "succeeded";
      row.snapshot_id = snapshotId;
      row.stats = {
        conversations_new: fresh,
        conversations_changed: run.committed - fresh,
        conversations_unchanged: conversations.size - run.committed,
        conversations_missing: 0,
        projects_new: 0,
        projects_total: projects.size,
      };
    }
    if (run.importId) log("system", "import.completed", "import", run.importId, { conversations_new: fresh, source: "provider" });
    // Every selected detail was read: nothing is left for a catch-up.
    liveSync.backlog = 0;
    catchUpAt = null;
    endLiveRun(run, liveSummary(run, at, complete ? "succeeded" : "partial", complete ? null : coverageGap, snapshotId));
    // The CLI runs its local analysis right after; a job runs it as its pipeline stages.
    if (!run.job) analyseFresh(run);
  }

  /** A hard upstream stop before any detail was read: nothing is published, and the job fails. */
  function stopLiveRun(run: MockLiveRun, issue: LiveSyncIssue, at: string) {
    endLiveRun(run, liveSummary(run, at, "failed", issue, null));
    const j = run.job;
    if (!j) return;
    j.status = "failed";
    j.started_at = j.started_at ?? j.created_at;
    j.finished_at = at;
    j.message = null;
    j.result = null;
    j.error = issue.code === "token_expired" ? "ChatGPT rejected the credential (token_expired)" : "ChatGPT blocked this host (blocked_cloudflare)";
    log("system", `${j.kind}.failed`, "job", j.id, {});
  }

  /** The final pass: new conversations get their final result, which supersedes any preview (kept in history). */
  function analyseFresh(run: MockLiveRun) {
    let published = 0;
    for (const d of run.queue) {
      const c = d.fresh ? conversations.get(d.id) : undefined;
      if (!c || (c.result && !c.result.provisional)) continue;
      if (c.result) c.history.unshift(c.result);
      c.result = buildResult(c.seed, c.projectId);
      published += 1;
    }
    if (published) classificationRevision += 1;
  }

  /**
   * Bring a run up to the clock. Idempotent: reading twice at the same time changes nothing, and a late read
   * catches up batch by batch (listing, batches of MOCK_BATCH_SIZE while fetching, the tail, finalize).
   */
  function advanceLiveRun(run: MockLiveRun, now: number = Date.now()) {
    if (run.ended) return;
    const f = (now - run.liveStart) / run.liveMs;
    if (f < 0) return;
    const at = new Date(now).toISOString();
    const total = run.queue.length;
    run.seen = f < LIST_END ? Math.floor((f / LIST_END) * run.seenTotal) : run.seenTotal;
    if (run.stop && f >= LIST_END) {
      run.requests = run.listRequests;
      stopLiveRun(run, run.stop, at);
      return;
    }
    run.stage = f < LIST_END ? "list" : f < FETCH_END ? "fetch" : f < IMPORT_END ? "import" : "verify";
    const fetched = f < LIST_END ? 0 : f >= FETCH_END ? total : Math.floor(((f - LIST_END) / (FETCH_END - LIST_END)) * total);
    run.fetched = Math.max(run.fetched, Math.min(total, fetched));
    run.requests = (f < LIST_END ? Math.floor((f / LIST_END) * run.listRequests) : run.listRequests) + run.fetched;
    const target = f >= FETCH_END ? total : Math.floor(run.fetched / MOCK_BATCH_SIZE) * MOCK_BATCH_SIZE;
    while (run.committed < target) commitBatch(run, Math.min(MOCK_BATCH_SIZE, target - run.committed), at);
    // The helper drains before finalize, so every committed batch has its previews by the end of the live step.
    while (run.previewed < run.batchEnds.length && (f >= 1 || f >= previewAt(run, run.previewed))) previewBatch(run, run.previewed);
    if (f >= 1) finalizeLiveRun(run, at);
  }

  /** Advance the current run through its job when it has one, so the job and the status always agree. */
  function settleLiveRun() {
    const run = currentRun;
    if (!run) return;
    if (run.job) jobView(run.job);
    else advanceLiveRun(run);
  }

  function runProgress(run: MockLiveRun): LiveSyncProgress | null {
    if (run.ended || Date.now() < run.liveStart) return null;
    return {
      run_id: run.runId,
      job_id: run.job?.id ?? null,
      job_kind: run.jobKind,
      started_at: run.startedAt,
      updated_at: new Date().toISOString(),
      stage: run.stage,
      conversations_seen: run.seen,
      details_total: run.stage === "list" ? null : run.queue.length,
      details_fetched: run.fetched,
      conversations_imported: run.committed,
      batches_committed: run.batches,
      conversations_classified: run.classified,
      requests: run.requests,
      import_id: run.importId,
    };
  }

  function liveJobMessage(run: MockLiveRun): string {
    if (run.stage === "list") return "Listing ChatGPT conversations";
    return `${run.fetched} of ${run.queue.length} details fetched; ${run.committed} imported`;
  }

  /** Job end: the pipeline analysed the new conversations; the result carries the run summary. */
  function finishLiveSync(j: MockJob) {
    const run = runsByJob.get(j.id);
    if (!run?.summary) return;
    analyseFresh(run);
    const complete = run.summary.status === "succeeded";
    j.message = complete ? "Live sync and pipeline finished" : "Live sync finished with unverified coverage; pipeline finished";
    j.result = { live_sync: structuredClone(run.summary) };
  }

  /** A queued sync that finds another run holding the lock ends busy, leaving that run's progress and summary alone. */
  function finishBusySync(j: MockJob) {
    const at = new Date().toISOString();
    j.message = "Another live sync was running";
    j.result = {
      live_sync: {
        started_at: j.created_at, finished_at: at, status: "busy", inventory_complete: false, requests: 0, conversations_seen: 0,
        details_fetched: 0, projects_seen: 0, import_id: null, snapshot_id: null, issue: { code: "busy", operation: null, http_status: null },
        conversations_imported: 0,
      } satisfies RunSummary,
    };
  }

  /** Start a job-backed live run (Sync now, or the hourly `sync`), optionally as if queued `agoMs` back. */
  function startLiveJob(kind: "chatgpt_sync" | "sync", agoMs = 0): string {
    settleLiveRun();
    const id = startJob(kind);
    const job = jobs.find((x) => x.id === id) as MockJob;
    if (currentRun && !currentRun.ended) {
      // A busy run sends no detail request and ends almost at once.
      job.durationMs = Math.min(jobDuration, 500);
      busyJobs.add(id);
      jobFinishers.set(id, finishBusySync);
      return id;
    }
    if (agoMs) job.created_at = new Date(Date.now() - agoMs).toISOString();
    const run = createLiveRun(job);
    runsByJob.set(id, run);
    currentRun = run;
    jobFinishers.set(id, finishLiveSync);
    return id;
  }

  function finishProbe(j: MockJob, mode: AuthMode) {
    const report = probeReport(mode, new Date().toISOString(), probeVariant);
    liveSync.last_probe[mode] = report;
    j.message = report.rows.some((r) => r.ok === false) ? "Connection check finished with failures" : "Connection check finished";
    j.result = { probe: structuredClone(report) };
  }

  // A run this browser did not start is already under way: listing done or nearly so on the first read.
  if (scenario === "running_scheduled") {
    const id = startLiveJob("sync", 0.2 * jobDuration);
    scheduledJob = jobs.find((x) => x.id === id) ?? null;
  } else if (scenario === "running_cli") {
    currentRun = createLiveRun(null, 0.15 * jobDuration);
  }

  const settingsState: SettingsResponse = {
    language: ["he", "en"],
    classification: {
      auto_move_threshold: 0.9,
      review_threshold: 0.7,
      minimum_candidate_margin: 0.15,
      independent_verification: true,
      allow_no_match: true,
      top_k_candidates: 5,
    },
    project_management: { auto_rename: true, rename_threshold: 0.95, auto_create: false, auto_merge: false, auto_delete: false, preserve_aliases: true },
    conversations: { scan_existing_projects: true, scan_unassigned: true, reclassify_existing: true, auto_move: true, auto_delete: false, auto_archive: false, modify_shared_projects: false },
    execution: { dry_run: mode === "dry_run", require_authorized_adapter: true, max_operations_per_batch: 25, verify_after_operation: true, stop_on_unexpected_error: true, rollback_enabled: true },
    sync: { incremental: true, interval_minutes: 60 },
    privacy: { store_credentials: false, redact_sensitive_data: true, local_processing_preferred: true },
    calibration: { min_heldout_labels: 200, max_ece: 0.05, min_auto_move_precision: 0.98 },
    llm: { provider: "openai_compatible", chat_model: "openai/gpt-4.1-mini", verifier_model: "google/gemini-3.5-flash-lite", timeout_seconds: 90, max_concurrency: 4 },
    embeddings: { provider: "hashing", model: "", dimensions: 512, local_fallback_model: "intfloat/multilingual-e5-large" },
    overrides: {},
  };

  const labels = { review: 12, import: 25 } as Record<string, number>;

  // Plan: seeded from three earlier review decisions plus one approved rename.
  const planId = "plan-0003";
  const planCreated = iso(DAY);
  const planItems: PlanItemRow[] = [];
  const addMoveItem = (convId: string, to: string, status: string, reason: string) => {
    const c = conversations.get(convId);
    if (!c) return;
    planItems.push({
      id: `pi-${planItems.length + 1}`,
      plan_id: planId,
      seq: planItems.length + 1,
      kind: "move",
      entity_id: convId,
      entity_title: c.seed.title,
      from_value: c.projectId,
      to_value: to,
      from_name: projectName(c.projectId),
      to_name: projectName(to),
      confidence: c.result?.raw_score ?? null,
      reason,
      evidence: c.result?.evidence ?? [],
      idempotency_key: `move:${convId}:${to}`,
      deep_link: `https://chatgpt.com/c/${convId}`,
      project_deep_link: `https://chatgpt.com/g/${to}/project`,
      status,
      marked_at: status === "pending" ? null : iso(20 * 3600_000),
      verified_at: status === "verified" ? iso(2 * DAY) : null,
    });
  };
  addMoveItem("c0a1e2b3-0011-4f00-9a00-000000000011", PROJECT_IDS.p3d, "marked_applied", "review: accepted suggestion");
  addMoveItem("c0a1e2b3-0023-4f00-9a00-000000000023", PROJECT_IDS.p3d, "pending", "review: accepted suggestion");
  addMoveItem("c0a1e2b3-0024-4f00-9a00-000000000024", PROJECT_IDS.fin, "pending", "review: accepted suggestion");
  addMoveItem("c0a1e2b3-0019-4f00-9a00-000000000019", PROJECT_IDS.trp, "stale", "review: chose Trip 2025 (conversation changed since)");
  planItems.push({
    id: `pi-${planItems.length + 1}`,
    plan_id: planId,
    seq: planItems.length + 1,
    kind: "rename",
    entity_id: PROJECT_IDS.p3d,
    entity_title: "3D Printer",
    from_value: "3D Printer",
    to_value: "3D Printing – P1S",
    from_name: "3D Printer",
    to_name: "3D Printing – P1S",
    confidence: 0.88,
    reason: "approved rename proposal",
    evidence: ["Filament jam in the extruder", "שכבה ראשונה לא נדבקת"],
    idempotency_key: `rename:${PROJECT_IDS.p3d}:3D Printing – P1S`,
    deep_link: `https://chatgpt.com/g/${PROJECT_IDS.p3d}/project`,
    project_deep_link: `https://chatgpt.com/g/${PROJECT_IDS.p3d}/project`,
    status: "pending",
    marked_at: null,
    verified_at: null,
  });
  for (const id of ["c0a1e2b3-0011-4f00-9a00-000000000011", "c0a1e2b3-0023-4f00-9a00-000000000023", "c0a1e2b3-0024-4f00-9a00-000000000024"]) {
    const c = conversations.get(id);
    if (c) c.reviewed = true;
  }
  const p3dProposal = nameProposals.get(PROJECT_IDS.p3d);
  if (p3dProposal) p3dProposal.status = "approved";

  const plans: PlanSummary[] = [
    { id: planId, created_at: planCreated, mode, status: "ready", summary: null },
    { id: "plan-0002", created_at: iso(9 * DAY), mode, status: "superseded", summary: { move: 2, rename: 0 } },
    { id: "plan-0001", created_at: iso(30 * DAY), mode, status: "superseded", summary: { move: 6, rename: 1 } },
  ];

  const operations: Operation[] = [
    {
      id: "op-0003",
      idempotency_key: `move:c0a1e2b3-0004-4f00-9a00-000000000004:${PROJECT_IDS.p3d}`,
      plan_item_id: "pi-old-7",
      operation_type: "move_conversation",
      entity_id: "c0a1e2b3-0004-4f00-9a00-000000000004",
      adapter: "manual",
      previous_state: { project_id: null },
      new_state: { project_id: PROJECT_IDS.p3d },
      status: "succeeded",
      rollback_status: "possible",
      error: null,
      created_at: iso(30 * DAY),
      executed_at: iso(29 * DAY),
      verified_at: iso(2 * DAY),
    },
    {
      id: "op-0002",
      idempotency_key: `move:c0a1e2b3-0009-4f00-9a00-000000000009:${PROJECT_IDS.hom}`,
      plan_item_id: "pi-old-4",
      operation_type: "move_conversation",
      entity_id: "c0a1e2b3-0009-4f00-9a00-000000000009",
      adapter: "manual",
      previous_state: { project_id: PROJECT_IDS.fin },
      new_state: { project_id: PROJECT_IDS.hom },
      status: "succeeded",
      rollback_status: "conflict",
      error: null,
      created_at: iso(30 * DAY),
      executed_at: iso(29 * DAY),
      verified_at: iso(29 * DAY),
    },
    {
      id: "op-0001",
      idempotency_key: `rename:${PROJECT_IDS.trp}:Trip 2025`,
      plan_item_id: "pi-old-1",
      operation_type: "rename_project",
      entity_id: PROJECT_IDS.trp,
      adapter: "manual",
      previous_state: { name: "trip" },
      new_state: { name: "Trip 2025" },
      status: "failed",
      rollback_status: "unsupported",
      error: "postcondition not met: next import still shows the old name",
      created_at: iso(31 * DAY),
      executed_at: iso(31 * DAY),
      verified_at: null,
    },
  ];

  const reliability = [0.05, 0.15, 0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85, 0.95].map((mid, i) => {
    const count = [0, 1, 2, 3, 4, 5, 6, 5, 7, 4][i] ?? 0;
    return {
      lo: round2(mid - 0.05),
      hi: round2(mid + 0.05),
      mean_confidence: count ? round2(mid + (hashString(`m${i}`) - 0.5) * 0.04) : null,
      accuracy: count ? round2(clamp01(mid - 0.08 + hashString(`a${i}`) * 0.1)) : null,
      count,
    };
  });
  const evalRuns: EvalRun[] = [
    {
      id: "eval-0002",
      created_at: iso(5 * DAY),
      dataset: "default",
      split: { train: 22, calibration: 8, test: 7 },
      metrics: {
        n: 37,
        precision_auto: 0.86,
        precision_auto_ci: [0.57, 0.98],
        coverage: 0.38,
        ece: 0.091,
        brier: 0.164,
        top1: 0.78,
        top3: 0.92,
        top5: 0.97,
        abstention_rate: 0.24,
        false_positive_rate: 0.05,
        by_language: {
          he: { n: 14, precision_auto: 0.83, coverage: 0.36, ece: 0.11, top1: 0.71 },
          en: { n: 18, precision_auto: 0.89, coverage: 0.41, ece: 0.08, top1: 0.83 },
          mixed: { n: 5, precision_auto: null, coverage: 0.2, ece: null, top1: 0.6 },
        },
        per_project: {
          [PROJECT_IDS.fin]: { tp: 9, fp: 1, fn: 2 },
          [PROJECT_IDS.p3d]: { tp: 7, fp: 0, fn: 1 },
          [PROJECT_IDS.prx]: { tp: 5, fp: 1, fn: 0 },
          [PROJECT_IDS.hom]: { tp: 4, fp: 1, fn: 2 },
        },
      },
      reliability,
      gate_passed: false,
      gate_reasons: ["only 7 held-out labels (need 200)", "ECE 0.091 > 0.05", "precision CI lower bound 0.57 < 0.98"],
    },
    {
      id: "eval-0001",
      created_at: iso(20 * DAY),
      dataset: "default",
      split: { train: 12, calibration: 4, test: 4 },
      metrics: {
        n: 20, precision_auto: 0.75, precision_auto_ci: [0.3, 0.95], coverage: 0.3, ece: 0.14, brier: 0.21,
        top1: 0.7, top3: 0.85, top5: 0.95, abstention_rate: 0.3, false_positive_rate: 0.1,
        by_language: { he: { n: 8, top1: 0.62 }, en: { n: 10, top1: 0.8 }, mixed: { n: 2, top1: 0.5 } },
        per_project: {},
      },
      reliability: reliability.map((b) => ({ ...b, count: Math.max(0, b.count - 2) })),
      gate_passed: false,
      gate_reasons: ["only 4 held-out labels (need 200)", "ECE 0.14 > 0.05"],
    },
  ];

  // Seed audit history (oldest first so ids increase over time).
  const seedAudit: Array<[number, string, string, string | null, string | null, unknown]> = [
    [33 * DAY, "user:admin", "import.completed", "import", "imp-0001", { conversations_new: 18 }],
    [31 * DAY, "user:admin", "plan.generated", "plan", "plan-0001", { move: 6, rename: 1 }],
    [29 * DAY, "user:admin", "plan_item.marked_applied", "plan_item", "pi-old-7", {}],
    [20 * DAY, "scheduler", "evaluation.completed", "evaluation_run", "eval-0001", { gate_passed: false }],
    [9 * DAY, "user:admin", "plan.generated", "plan", "plan-0002", { move: 2 }],
    [5 * DAY, "scheduler", "evaluation.completed", "evaluation_run", "eval-0002", { gate_passed: false }],
    [2 * DAY, "user:admin", "import.completed", "import", "imp-0002", { conversations_new: 4, conversations_changed: 2 }],
    [2 * DAY - 60_000, "system", "pipeline.completed", "job", "job-0002", { classified: 22 }],
    [2 * DAY - 70_000, "system", "plan_item.verified", "plan_item", "pi-old-7", { postcondition: "membership matches" }],
    [30 * 3600_000, "user:admin", "review.accept", "conversation", "c0a1e2b3-0011-4f00-9a00-000000000011", { project_id: PROJECT_IDS.p3d }],
    [29 * 3600_000, "user:admin", "review.accept", "conversation", "c0a1e2b3-0023-4f00-9a00-000000000023", { project_id: PROJECT_IDS.p3d }],
    [28 * 3600_000, "user:admin", "review.accept", "conversation", "c0a1e2b3-0024-4f00-9a00-000000000024", { project_id: PROJECT_IDS.fin }],
    [26 * 3600_000, "user:admin", "name.approve", "project", PROJECT_IDS.p3d, { name: "3D Printing – P1S" }],
    [DAY, "user:admin", "plan.generated", "plan", planId, { move: 4, rename: 1 }],
    [20 * 3600_000, "user:admin", "plan_item.marked_applied", "plan_item", "pi-1", {}],
  ];
  for (const [ago, actor, action, et, eid, details] of seedAudit) log(actor, action, et, eid, details, ago);

  // ------------------------------------------------------------------ helpers
  const delay = <T>(value: T | (() => T)): Promise<T> =>
    new Promise((resolve, reject) => {
      const run = () => {
        try {
          if (!loggedIn) throw new ApiError(401, "Not authenticated");
          resolve(typeof value === "function" ? (value as () => T)() : value);
        } catch (e) {
          reject(e);
        }
      };
      if (latency > 0) setTimeout(run, latency * (0.6 + Math.random() * 0.8));
      else queueMicrotask(run);
    });

  const clone = <T>(v: T): T => structuredClone(v);

  function convRow(c: MockConversation): ConvRow {
    const r = c.result;
    return {
      id: c.seed.id,
      title: c.seed.title,
      current_project_id: c.projectId,
      current_project_name: projectName(c.projectId),
      language: c.seed.language,
      created_at: c.createdAt,
      updated_at: c.updatedAt,
      message_count: c.seed.messages.length,
      decision: r?.decision ?? null,
      target_project_id: r?.target_project_id ?? null,
      target_project_name: projectName(r?.target_project_id ?? null),
      confidence: r?.calibrated_confidence ?? null,
      raw_score: r?.raw_score ?? null,
      verification_status: r?.verification_status ?? null,
      deep_link: `https://chatgpt.com/c/${c.seed.id}`,
      provisional: r?.provisional ?? false,
    };
  }

  function convDetail(c: MockConversation): ConvDetail {
    return {
      ...convRow(c),
      summary: c.seed.summary,
      primary_intent: c.seed.intent,
      topics: c.seed.topics,
      entities: c.seed.entities,
      branch_count: c.seed.branches ?? 1,
      is_archived: false,
      membership_known: true,
      content_hash: c.result?.content_hash ?? "sha256:0",
    };
  }

  function messages(c: MockConversation): Msg[] {
    return c.seed.messages.map(([role, text], i) => ({
      id: `${c.seed.id}-m${i}`,
      role,
      text,
      created_at: new Date(new Date(c.createdAt).getTime() + i * 60_000).toISOString(),
      position: i,
      content_type: "text",
    }));
  }

  function resultView(c: MockConversation, r: ClassificationResult | null = c.result): ClassificationResult | null {
    if (!r) return null;
    return {
      ...r,
      current_project_id: c.projectId,
      current_project_name: projectName(c.projectId),
      target_project_name: projectName(r.target_project_id),
      runner_up_project_name: projectName(r.runner_up_project_id),
      candidates: r.candidates.map((cand) => ({ ...cand, project_name: projectName(cand.project_id), is_current: cand.project_id === c.projectId })),
    };
  }

  function projectRow(p: MockProject): ProjectRow {
    const seed = Object.values(SEED_PROJECTS).find((s) => s.id === p.id);
    const count = [...conversations.values()].filter((c) => c.projectId === p.id).length;
    return {
      id: p.id,
      current_name: projectName(p.id) ?? p.id,
      name_known: p.name !== null,
      suggested_name: nameProposals.get(p.id)?.proposed_name ?? null,
      conversation_count: count,
      profile_confidence: count ? (seed?.confidence ?? null) : null,
      profile_version: seed?.version ?? 0,
      is_empty: count === 0,
      is_ambiguous: Boolean(seed?.ambiguous),
      sharing_status: p.sharing,
      purpose: count ? (seed?.purpose ?? null) : null,
      primary_topics: seed?.topics ?? [],
      aliases: p.aliases.map((a) => a.alias),
      deep_link: `https://chatgpt.com/g/${p.id}/project`,
    };
  }

  function reviewQueue(): MockConversation[] {
    return [...conversations.values()]
      .filter((c) => c.result?.decision === "REVIEW" && !c.reviewed)
      .sort((a, b) => (b.result?.raw_score ?? 0) - (a.result?.raw_score ?? 0));
  }

  function reviewItem(c: MockConversation): ReviewItem {
    const r = resultView(c);
    if (!r) throw new Error("review item without result");
    return {
      conversation: { ...convRow(c), summary: c.seed.summary },
      result: r,
      preview: messages(c)
        .filter((m) => m.role === "user")
        .slice(0, 3)
        .map((m) => ({ ...m, text: m.text.length > 280 ? `${m.text.slice(0, 280)}…` : m.text })),
    };
  }

  function currentPlanDetail(id: string): PlanDetail {
    const plan = plans.find((p) => p.id === id);
    if (!plan) throw new ApiError(404, "Plan not found");
    const items = id === planId ? planItems : [];
    const summary: Record<string, number> = {};
    for (const it of items) {
      summary[it.kind] = (summary[it.kind] ?? 0) + 1;
      summary[it.status] = (summary[it.status] ?? 0) + 1;
    }
    return { plan: { ...plan, summary: id === planId ? summary : plan.summary }, items };
  }

  function stats(): Stats {
    const convs = [...conversations.values()];
    const projs = [...projects.values()].map(projectRow);
    const decisions = Object.fromEntries(DECISIONS.map((d) => [d, 0])) as Record<Decision, number>;
    for (const c of convs) if (c.result) decisions[c.result.decision] += 1;
    const languages = { he: 0, en: 0, mixed: 0, unknown: 0 };
    for (const c of convs) languages[c.seed.language] += 1;
    const planCounts = { pending: 0, marked_applied: 0, verified: 0 };
    for (const it of planItems) if (it.status in planCounts) planCounts[it.status as keyof typeof planCounts] += 1;
    const last = evalRuns[0];
    return {
      projects_total: projs.length,
      projects_named: projs.filter((p) => p.name_known).length,
      projects_unnamed: projs.filter((p) => !p.name_known).length,
      projects_empty: projs.filter((p) => p.is_empty).length,
      conversations_total: convs.length,
      assigned: convs.filter((c) => c.projectId).length,
      unassigned: convs.filter((c) => !c.projectId).length,
      membership_unknown: 0,
      analyzed: convs.length,
      classified: convs.filter((c) => c.result).length,
      unclassified: convs.filter((c) => !c.result).length,
      decisions,
      rename_proposals: [...nameProposals.values()].filter((n) => n.proposed_name && n.status !== "rejected").length,
      overlaps: overlaps.length,
      review_open: reviewQueue().length,
      plan: planCounts,
      operations_failed: operations.filter((o) => o.status === "failed").length,
      labels: Object.values(labels).reduce((a, b) => a + b, 0),
      languages,
      confidence_histogram: { basis: "raw", bins: binConfidences(convs.map((c) => c.result?.raw_score ?? null)) },
      last_evaluation: last ? { created_at: last.created_at, metrics: last.metrics, gate_passed: last.gate_passed } : null,
    };
  }

  function gateReasons(): string[] {
    const last = evalRuns[0];
    if (!last) return ["no evaluation run yet"];
    return last.gate_reasons;
  }

  function startJob(kind: string): string {
    jobSeq += 1;
    const id = `job-${String(jobSeq).padStart(4, "0")}`;
    const t = new Date().toISOString();
    jobs.unshift({
      id, kind, status: "queued", stage: null, progress: 0, message: "Queued", created_at: t, started_at: null,
      finished_at: null, error: null, result: null, durationMs: jobDuration,
    });
    return id;
  }

  function jobView(j: MockJob): Job {
    if (j.status === "succeeded" || j.status === "failed" || j.durationMs === 0) {
      const { durationMs: _d, ...done } = j;
      return { ...done };
    }
    const now = Date.now();
    const run = runsByJob.get(j.id);
    if (run) {
      advanceLiveRun(run, now);
      if ((j.status as Job["status"]) === "failed") return jobView(j); // stopped upstream
    }
    const { durationMs, ...rest } = j;
    const elapsed = now - new Date(j.created_at).getTime();
    const stages = busyJobs.has(j.id) ? ["list"] : (JOB_STAGES[j.kind] ?? ["run"]);
    if (elapsed >= durationMs) {
      j.status = "succeeded";
      j.progress = 1;
      j.stage = stages[stages.length - 1] ?? null;
      j.message = j.kind === "import" ? "Import and pipeline finished" : "Finished";
      j.started_at = j.started_at ?? j.created_at;
      j.finished_at = new Date().toISOString();
      j.result = j.kind === "import" ? { import_id: imports[0]?.id ?? null } : {};
      if (j.kind === "import") {
        const row = imports[0];
        if (row && row.status === "running") {
          row.status = "succeeded";
          row.stats = { conversations_new: 0, conversations_changed: 0, conversations_unchanged: conversations.size, conversations_missing: 0, projects_new: 0, projects_total: projects.size };
        }
      }
      const finish = jobFinishers.get(j.id);
      jobFinishers.delete(j.id);
      finish?.(j);
      const outcome = j.status as Job["status"]; // a finisher may have failed the job
      log("system", `${j.kind}.${outcome === "failed" ? "failed" : "completed"}`, "job", j.id, {});
      const { durationMs: _d, ...done } = j;
      return { ...done };
    }
    const frac = elapsed / durationMs;
    const queued = elapsed < Math.min(400, durationMs * 0.1);
    let stage: string | null;
    let message: string;
    if (run && !run.ended && now >= run.liveStart) {
      stage = run.stage;
      message = liveJobMessage(run);
    } else if (run && !run.ended) {
      // Only the scheduled job has an inbox step before its live step.
      stage = j.kind === "sync" ? "inbox" : "list";
      message = j.kind === "sync" ? "Checking the inbox" : "Listing ChatGPT conversations";
    } else {
      // After the live step only the pipeline is left; other jobs walk their stages evenly.
      const [, liveEnd] = run ? (LIVE_SPAN[j.kind] ?? [0, 0]) : [0, 0];
      const steps = run ? LIVE_PIPELINE_STAGES : stages;
      const idx = Math.min(steps.length - 1, Math.max(0, Math.floor(((frac - liveEnd) / (1 - liveEnd)) * steps.length)));
      stage = steps[idx] ?? null;
      message = `Running ${stage}…`;
    }
    return {
      ...rest,
      status: queued ? "queued" : "running",
      started_at: j.created_at,
      stage: queued ? null : stage,
      progress: round2(frac),
      message: queued ? "Queued" : message,
    };
  }

  const csvCell = (v: unknown) => {
    const s = v === null || v === undefined ? "" : String(v);
    return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };

  // ------------------------------------------------------------------ API
  const api: Api = {
    login: (username, password) =>
      new Promise((resolve, reject) => {
        setTimeout(() => {
          if (!username || password === "wrong" || !password) {
            reject(new ApiError(401, "Invalid username or password"));
            return;
          }
          loggedIn = true;
          resolve({ user: username });
        }, latency);
      }),
    logout: () => {
      const p = delay({ ok: true });
      p.then(() => {
        loggedIn = false;
      }).catch(() => undefined);
      return p;
    },
    me: () => delay(() => ({ user: "admin" })),
    status: () =>
      delay((): Status => {
        const live = liveSyncView();
        const catchUp = live.next_run?.reason === "catch_up" ? live.next_run.at : null;
        return {
          version: "0.1.0",
          mode,
          llm: {
            provider: "openai_compatible",
            model: "openai/gpt-4.1-mini",
            verifier_model: "google/gemini-3.5-flash-lite",
            configured: llmConfigured,
            sends_data_off_host: llmConfigured,
            redaction: true,
            tracing: false,
          },
          embeddings: { model_id: llmConfigured ? "openai/text-embedding-3-large" : "hashing:512", local: !llmConfigured },
          calibration_gate: { open: false, reasons: gateReasons() },
          write_adapter: {
            name: "manual",
            enabled: mode === "live",
            kill_switch: mode !== "live",
            capabilities: { read: true, move_conversation: mode === "live", rename_project: false },
            reason: mode === "live" ? null : "no authorized write adapter; dry-run manifest only",
          },
          scheduler: {
            enabled: true,
            interval_minutes: Number(settingsState.sync.interval_minutes),
            // The earlier armed job: a catch-up before the next tick.
            next_run: catchUp ?? intervalAt,
            next_run_reason: catchUp ? "catch_up" : "interval",
            last_run: scheduledJob
              ? { at: scheduledJob.created_at, status: jobView(scheduledJob).status }
              : { at: iso(23 * 60_000), status: "succeeded: no new export in inbox" },
          },
          last_import: imports[0]
            ? { id: imports[0].id, imported_at: imports[0].imported_at, source_name: imports[0].source_name, status: imports[0].status }
            : null,
          live_sync: live,
        };
      }),
    stats: () => delay(() => clone(stats())),

    uploadImport: (file, opts = {}) =>
      new Promise((resolve, reject) => {
        if (!/\.(zip|json)$/i.test(file.name)) {
          reject(new ApiError(400, "Upload a ChatGPT export .zip or a conversations JSON file"));
          return;
        }
        let p = 0;
        const step = () => {
          if (opts.signal?.aborted) {
            reject(new DOMException("Upload cancelled", "AbortError"));
            return;
          }
          p = Math.min(1, p + 0.2);
          opts.onProgress?.(p);
          if (p < 1) setTimeout(step, latency ? 120 : 0);
          else {
            const id = startJob("import");
            imports.unshift({
              id: `imp-${String(imports.length + 1).padStart(4, "0")}`,
              source_name: file.name,
              imported_at: new Date().toISOString(),
              status: "running",
              snapshot_id: null,
              stats: null,
              missing_fields: { "project.name": projects.size },
              error: null,
            });
            log("user:admin", "import.started", "job", id, { source_name: file.name });
            resolve({ job_id: id });
          }
        };
        setTimeout(step, latency ? 120 : 0);
      }),
    listImports: () => delay(() => clone(imports)),
    submitProjectMetadata: (entries) =>
      delay(() => {
        let updated = 0;
        const errors: string[] = [];
        for (const e of entries) {
          let id = e.id;
          if (!id && e.url) {
            const m = /\/g\/(g-p-[0-9a-f]{32})/i.exec(e.url);
            id = m?.[1];
            if (!id) {
              errors.push(`not a chatgpt.com project URL: ${e.url}`);
              continue;
            }
          }
          const p = id ? projects.get(id) : undefined;
          if (!p) {
            errors.push(`unknown project ${id ?? "(no id)"}`);
            continue;
          }
          if (e.name && e.name !== p.name) {
            if (p.name) p.aliases.push({ alias: p.name, source: "previous_name" });
            p.name = e.name.trim();
          }
          if (e.sharing_status) p.sharing = e.sharing_status;
          if (e.instructions !== undefined) p.instructions = e.instructions;
          updated += 1;
          log("user:admin", "project.metadata", "project", p.id, { name: e.name ?? null, sharing_status: e.sharing_status ?? null });
        }
        return { updated, created: 0, errors };
      }),
    runPipeline: () =>
      delay(() => {
        const id = startJob("pipeline");
        log("user:admin", "pipeline.started", "job", id, {});
        return { job_id: id };
      }),
    listJobs: (limit = 20) => delay(() => jobs.slice(0, limit).map(jobView)),
    getJob: (id) =>
      delay(() => {
        const j = jobs.find((x) => x.id === id);
        if (!j) throw new ApiError(404, "Job not found");
        return jobView(j);
      }),

    liveSyncStatus: () => delay(liveSyncView),
    startLiveSync: () =>
      delay(() => {
        if (!liveSync.enabled) throw new ApiError(409, "Live sync is disabled (ORGANIZER_LIVE_SYNC_ENABLED is not true)");
        if (!liveSync.configured) throw new ApiError(409, `No ChatGPT credential is provisioned for ${liveSync.auth_mode}`);
        refuseDuringCooldown();
        const running = activeJob("chatgpt_sync");
        if (running) return { job_id: running.id };
        const id = startLiveJob("chatgpt_sync");
        log("user:admin", "chatgpt_sync.started", "job", id, {});
        return { job_id: id };
      }),
    startLiveSyncProbe: (authMode) =>
      delay(() => {
        if (!(AUTH_MODES as readonly string[]).includes(authMode)) throw new ApiError(422, "auth_mode must be bearer_only or session_context");
        if (!liveSync.probe_modes.includes(authMode)) throw new ApiError(409, `No ChatGPT credential is provisioned for ${authMode}`);
        refuseDuringCooldown();
        const running = activeJob("chatgpt_probe");
        if (running) return { job_id: running.id };
        const id = startJob("chatgpt_probe");
        jobFinishers.set(id, (j) => finishProbe(j, authMode));
        log("user:admin", "chatgpt_probe.started", "job", id, { auth_mode: authMode });
        return { job_id: id };
      }),

    listProjects: () => delay(() => [...projects.values()].map(projectRow)),
    getProject: (id) =>
      delay((): ProjectDetail => {
        const p = projects.get(id);
        if (!p) throw new ApiError(404, "Project not found");
        const row = projectRow(p);
        const seed = Object.values(SEED_PROJECTS).find((s) => s.id === id);
        const members = [...conversations.values()].filter((c) => c.projectId === id);
        const outlier = members.find((c) => c.result && c.result.target_project_id !== id);
        const representative = members.filter((c) => c !== outlier).slice(0, 3);
        const profile = row.is_empty || !seed
          ? null
          : {
              project_id: id,
              current_name: row.current_name,
              name_known: row.name_known,
              suggested_name: row.suggested_name,
              purpose: seed.purpose,
              primary_topics: seed.topics,
              excluded_topics: seed.excluded,
              unique_entities: seed.entities,
              aliases: row.aliases,
              representative_conversation_ids: representative.map((c) => c.seed.id),
              outlier_conversation_ids: outlier ? [outlier.seed.id] : [],
              conversation_count: row.conversation_count,
              is_empty: row.is_empty,
              is_ambiguous: row.is_ambiguous,
              profile_confidence: seed.confidence ?? 0,
              profile_version: seed.version,
              snapshot_id: "snap-0002",
              method: llmConfigured ? "llm" : "heuristic",
            };
        const ov = overlaps.filter((o) => o.project_a === id || o.project_b === id).map((o) => ({
          ...o,
          project_a_name: projectName(o.project_a) ?? o.project_a,
          project_b_name: projectName(o.project_b) ?? o.project_b,
        }));
        const np = nameProposals.get(id);
        return clone({
          project: row,
          profile,
          aliases: p.aliases,
          representative: representative.map(convRow),
          outliers: outlier ? [convRow(outlier)] : [],
          name_proposal: np
            ? {
                project_id: np.project_id, current_name: row.current_name, proposed_name: np.proposed_name, confidence: np.confidence,
                calibrated_confidence: np.calibrated_confidence, evidence: np.evidence, rationale: np.rationale, status: np.status,
                blocked_reasons: np.blocked_reasons,
              }
            : null,
          overlaps: ov,
        });
      }),
    patchProject: (id, patch) =>
      delay(() => {
        const p = projects.get(id);
        if (!p) throw new ApiError(404, "Project not found");
        if (patch.name !== undefined) {
          const name = patch.name.trim();
          if (!name) throw new ApiError(422, "name must not be empty");
          if (p.name && p.name !== name) p.aliases.push({ alias: p.name, source: "previous_name" });
          p.name = name;
        }
        if (patch.sharing_status) p.sharing = patch.sharing_status;
        if (patch.instructions !== undefined) p.instructions = patch.instructions;
        log("user:admin", "project.update", "project", id, { ...patch });
        return projectRow(p);
      }),

    listConversations: (q = {}) =>
      delay(() => {
        let rows = [...conversations.values()];
        if (q.project_id === "none") rows = rows.filter((c) => !c.projectId);
        else if (q.project_id) rows = rows.filter((c) => c.projectId === q.project_id);
        if (q.decision) rows = rows.filter((c) => c.result?.decision === q.decision);
        if (q.language) rows = rows.filter((c) => c.seed.language === q.language);
        if (q.q) {
          const needle = q.q.toLowerCase();
          rows = rows.filter((c) => [c.seed.title, c.seed.summary, ...c.seed.topics].join(" ").toLowerCase().includes(needle));
        }
        const sort = q.sort ?? "updated_desc";
        rows.sort((a, b) => {
          if (sort === "title") return a.seed.title.localeCompare(b.seed.title);
          if (sort === "confidence_desc") return (b.result?.raw_score ?? -1) - (a.result?.raw_score ?? -1);
          return b.updatedAt.localeCompare(a.updatedAt);
        });
        const offset = q.offset ?? 0;
        const limit = q.limit ?? 50;
        return { total: rows.length, items: rows.slice(offset, offset + limit).map(convRow) };
      }),
    getConversation: (id) =>
      delay(() => {
        const c = conversations.get(id);
        if (!c) throw new ApiError(404, "Conversation not found");
        const r = resultView(c);
        const history = r ? [r, ...c.history.map((h) => resultView(c, h) as ClassificationResult)] : [];
        return clone({ conversation: convDetail(c), messages: messages(c), result: r, history });
      }),
    search: (q, limit = 20) =>
      delay(() => {
        const terms = q.toLowerCase().split(/\s+/).filter(Boolean);
        if (!terms.length) return { items: [] };
        const scored = [...conversations.values()]
          .map((c) => {
            const hay = [c.seed.title, c.seed.summary, ...c.seed.topics, ...c.seed.entities, ...c.seed.messages.map((m) => m[1])].join(" ").toLowerCase();
            const hits = terms.filter((t) => hay.includes(t)).length;
            return { c, score: hits / terms.length };
          })
          .filter((x) => x.score > 0)
          .sort((a, b) => b.score - a.score)
          .slice(0, limit);
        return { items: scored.map(({ c, score }) => ({ ...convRow(c), score: round2(score) })) };
      }),

    listNames: () =>
      delay(() =>
        [...nameProposals.values()].map((n) => ({
          ...n,
          current_name: projectName(n.project_id) ?? n.project_id,
          project_name: projectName(n.project_id) ?? n.project_id,
          conversation_count: [...conversations.values()].filter((c) => c.projectId === n.project_id).length,
        })),
      ),
    decideName: (projectId, action, name) =>
      delay(() => {
        const n = nameProposals.get(projectId);
        if (!n) throw new ApiError(404, "No name proposal for this project");
        if (action === "approve" && !(name ?? n.proposed_name)) throw new ApiError(422, "Nothing to approve: the proposal keeps the current name");
        n.status = action === "approve" ? "approved" : "rejected";
        if (name) n.proposed_name = name;
        log("user:admin", `name.${action}`, "project", projectId, { name: name ?? n.proposed_name });
        const { project_name: _pn, conversation_count: _cc, ...proposal } = n;
        return clone(proposal);
      }),
    listOverlaps: () =>
      delay(() =>
        overlaps.map((o) => ({ ...o, project_a_name: projectName(o.project_a) ?? o.project_a, project_b_name: projectName(o.project_b) ?? o.project_b })),
      ),
    listReview: (limit = 50, offset = 0) =>
      delay(() => {
        const q = reviewQueue();
        return clone({ total: q.length, items: q.slice(offset, offset + limit).map(reviewItem) });
      }),
    submitReview: (conversationId, req) =>
      delay(() => {
        const c = conversations.get(conversationId);
        if (!c || !c.result) throw new ApiError(404, "Conversation not in the review queue");
        if (req.result_id && req.result_id !== c.result.id) throw new ApiError(409, "The suggestion was replaced; reload the review queue");
        if (req.action === "choose") {
          const ok = req.project_id && (req.project_id === NO_MATCH || projects.has(req.project_id));
          if (!ok) throw new ApiError(422, "project_id must be an existing project");
        }
        c.reviewed = true;
        let labelId: string | null = null;
        if (req.action !== "skip") {
          labels.review = (labels.review ?? 0) + 1;
          labelId = `lbl-${labels.review}`;
          const to = req.action === "accept" ? c.result.target_project_id : req.action === "choose" ? req.project_id ?? null : null;
          if (to && to !== NO_MATCH && to !== c.projectId) addMoveItem(conversationId, to, "pending", `review: ${req.action}`);
        }
        log("user:admin", `review.${req.action}`, "conversation", conversationId, { project_id: req.project_id ?? null });
        return { ok: true, label_id: labelId, next_conversation_id: reviewQueue()[0]?.seed.id ?? null };
      }),

    createPlan: () =>
      delay(() => {
        const current = plans.find((p) => p.id === planId);
        if (current) current.created_at = new Date().toISOString();
        log("user:admin", "plan.generated", "plan", planId, { items: planItems.length });
        return { plan_id: planId };
      }),
    listPlans: () => delay(() => plans.map((p) => (p.id === planId ? currentPlanDetail(p.id).plan : p))),
    getPlan: (id) => delay(() => clone(currentPlanDetail(id))),
    markPlanItem: (pid, itemId, status) =>
      delay(() => {
        const it = planItems.find((x) => x.id === itemId && pid === planId);
        if (!it) throw new ApiError(404, "Plan item not found");
        if (it.status === "verified") throw new ApiError(409, "Item already verified by an import", { reasons: ["verified items cannot be changed"] });
        it.status = status;
        it.marked_at = status === "pending" ? null : new Date().toISOString();
        log("user:admin", `plan_item.${status}`, "plan_item", itemId, {});
        return clone(it);
      }),
    exportPlan: (pid, format) =>
      delay((): DownloadedFile => {
        const { plan, items } = currentPlanDetail(pid);
        let text: string;
        let type: string;
        if (format === "json") {
          text = JSON.stringify({ plan, items }, null, 2);
          type = "application/json";
        } else if (format === "csv") {
          const cols = ["seq", "kind", "entity_id", "entity_title", "from_name", "to_name", "confidence", "status", "deep_link"] as const;
          text = [cols.join(","), ...items.map((it) => cols.map((k) => csvCell(it[k])).join(","))].join("\n");
          type = "text/csv";
        } else {
          text = [
            `# Organization plan ${plan.id}`,
            "",
            "Dry run: apply each item by hand in ChatGPT, then mark it applied. The next import verifies it.",
            "",
            ...items.map((it) => `- [${it.status === "pending" ? " " : "x"}] ${it.kind === "move" ? `Move “${it.entity_title}” to **${it.to_name}**` : `Rename **${it.from_name}** to **${it.to_name}**`} — ${it.deep_link}`),
          ].join("\n");
          type = "text/markdown";
        }
        return { blob: new Blob([text], { type }), filename: `plan-${pid}.${format}` };
      }),
    applyPlan: () =>
      delay(() => {
        const reasons = [
          ...(mode === "dry_run" ? ["execution.dry_run is true"] : []),
          "no authorized write adapter; dry-run manifest only",
          ...gateReasons().map((r) => `release gate closed: ${r}`),
        ];
        throw new ApiError(409, "Plan cannot be applied automatically", { reasons });
      }),
    listOperations: (limit = 50, offset = 0) => delay(() => clone({ total: operations.length, items: operations.slice(offset, offset + limit) })),
    rollbackOperation: (id) =>
      delay(() => {
        const op = operations.find((o) => o.id === id);
        if (!op) throw new ApiError(404, "Operation not found");
        if (op.rollback_status === "conflict")
          throw new ApiError(409, "Rollback would overwrite a later change", { reasons: ["the conversation was moved again after this operation"] });
        if (op.rollback_status !== "possible")
          throw new ApiError(409, "Rollback is not supported for this operation", { reasons: [`rollback_status is ${op.rollback_status ?? "unknown"}`] });
        op.rollback_status = "rolled_back";
        op.status = "rolled_back";
        log("user:admin", "operation.rollback", "operation", id, { manual: true });
        return clone(op);
      }),
    listAudit: (q = {}) =>
      delay(() => {
        const rows = q.action ? audit.filter((a) => a.action.includes(q.action ?? "")) : audit;
        const offset = q.offset ?? 0;
        const limit = q.limit ?? 50;
        return clone({ total: rows.length, items: rows.slice(offset, offset + limit) });
      }),

    getCalibration: () =>
      delay((): CalibrationResponse => {
        const total = Object.values(labels).reduce((a, b) => a + b, 0);
        return clone({
          gate: { open: false, reasons: gateReasons() },
          labels: { total, by_source: { ...labels }, heldout_needed: 200 },
          active_calibrator: null,
          last_run: evalRuns[0] ?? null,
          runs: evalRuns,
        });
      }),
    runCalibration: () =>
      delay(() => {
        const id = startJob("evaluate");
        log("user:admin", "evaluation.started", "job", id, {});
        return { job_id: id };
      }),
    importLabels: (file) =>
      delay(() => {
        if (!/\.jsonl?$/i.test(file.name)) throw new ApiError(400, "Upload a .jsonl file");
        labels.import = (labels.import ?? 0) + 5;
        return { imported: 5, skipped: 1, errors: ["line 7: unknown conversation id"] };
      }),

    getSettings: () => delay(() => clone(settingsState)),
    updateSettings: (update) =>
      delay(() => {
        const c = update.classification;
        if (c?.auto_move_threshold !== undefined && c.auto_move_threshold < AUTO_MOVE_HARD_MINIMUM)
          throw new ApiError(422, "auto_move_threshold cannot be below 0.90 (hard minimum)");
        if (c) {
          for (const [k, v] of Object.entries(c)) {
            if (typeof v !== "number" || v < 0 || v > 1) throw new ApiError(422, `${k} must be between 0 and 1`);
          }
          Object.assign(settingsState.classification, c);
        }
        if (update.sync?.interval_minutes !== undefined) {
          if (update.sync.interval_minutes < 5) throw new ApiError(422, "interval_minutes must be at least 5");
          settingsState.sync.interval_minutes = update.sync.interval_minutes;
        }
        settingsState.overrides = { ...settingsState.overrides, ...update };
        log("user:admin", "settings.update", "settings", null, update);
        return clone(settingsState);
      }),
  };
  return api;
}
