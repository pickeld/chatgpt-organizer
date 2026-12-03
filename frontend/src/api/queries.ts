/**
 * TanStack Query hooks over the Api. Query keys are centralised so mutations can invalidate precisely.
 */
import { keepPreviousData, type QueryClient, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, useContext, useEffect, useRef, useState } from "react";

import { liveSyncPollMs } from "@/lib/liveSync";

import { useApi } from "./context";
import { isApiError } from "./errors";
import type { AuthMode, ConversationQuery, Job, LiveSyncStatus, ProjectMetadataEntry, ProjectPatch, ReviewRequest, RunSummary, SettingsUpdate } from "./types";

export const qk = {
  me: ["me"] as const,
  status: ["status"] as const,
  stats: ["stats"] as const,
  imports: ["imports"] as const,
  jobs: ["jobs"] as const,
  job: (id: string) => ["jobs", id] as const,
  projects: ["projects"] as const,
  project: (id: string) => ["projects", id] as const,
  conversations: (q: ConversationQuery) => ["conversations", q] as const,
  conversation: (id: string) => ["conversation", id] as const,
  search: (q: string) => ["search", q] as const,
  names: ["names"] as const,
  overlaps: ["overlaps"] as const,
  review: ["review"] as const,
  plans: ["plans"] as const,
  plan: (id: string) => ["plans", id] as const,
  operations: (limit: number, offset: number) => ["operations", limit, offset] as const,
  audit: (q: { limit: number; offset: number; action?: string }) => ["audit", q] as const,
  calibration: ["calibration"] as const,
  settings: ["settings"] as const,
  liveSync: ["live-sync"] as const,
};

export const isJobActive = (j: Pick<Job, "status"> | undefined) => j?.status === "queued" || j?.status === "running";

export function useStatus() {
  const api = useApi();
  return useQuery({ queryKey: qk.status, queryFn: () => api.status(), refetchInterval: 60_000 });
}

export function useStats() {
  const api = useApi();
  return useQuery({ queryKey: qk.stats, queryFn: () => api.stats() });
}

export function useJobs(limit = 10) {
  const api = useApi();
  return useQuery({
    queryKey: [...qk.jobs, limit],
    queryFn: () => api.listJobs(limit),
    refetchInterval: (q) => (q.state.data?.some(isJobActive) ? 1500 : 30_000),
  });
}

/** Poll a job until it finishes. */
export function useJob(id: string | null | undefined, enabled = true, intervalMs = 1000) {
  const api = useApi();
  return useQuery({
    queryKey: qk.job(id ?? ""),
    queryFn: () => api.getJob(id as string),
    enabled: Boolean(id) && enabled,
    refetchInterval: (q) => (q.state.data && !isJobActive(q.state.data) ? false : intervalMs),
  });
}

/** How often the shell polls the job behind a run it did not start, through that job's pipeline. */
const FOLLOW_JOB_MS = 5000;

/** True below the app shell, whose watcher already polls the live sync status for every page. */
const LiveSyncPolledAbove = createContext(false);
export const LiveSyncPollProvider = LiveSyncPolledAbove.Provider;

/** The live sync status, polled at {@link liveSyncPollMs} unless the shell above already polls it. */
export function useLiveSyncStatus() {
  const api = useApi();
  const polledAbove = useContext(LiveSyncPolledAbove);
  return useQuery({
    queryKey: qk.liveSync,
    queryFn: () => api.liveSyncStatus(),
    refetchInterval: polledAbove ? false : (q) => liveSyncPollMs(q.state.data),
  });
}

const invalidate = (qc: QueryClient, keys: ReadonlyArray<readonly unknown[]>, opts?: { cancelRefetch: boolean }) => {
  for (const queryKey of keys) void qc.invalidateQueries({ queryKey }, opts);
};
/** A fetch already in flight (a page loading mid-run) counts as the refresh instead of being cancelled and repeated. */
const KEEP_IN_FLIGHT = { cancelRefetch: false };

/** Inventory a committed batch can change. Prefix keys cover every page/filter of a list and project details. */
const INVENTORY_KEYS = [qk.stats, qk.projects, qk.imports, qk.status, ["conversations"]] as const;
/** Imports also verify marked plan items against the new snapshot. */
const VERIFICATION_KEYS = [["plans"], ["operations"], ["audit"]] as const;
/** Derived by the pipeline, which runs once after the live step. */
const ANALYSIS_KEYS = [qk.review, qk.names, qk.overlaps] as const;
/** Everything that shows a classification result: prefixes cover every list page, conversation, project and search term. */
const CLASSIFICATION_KEYS = [qk.review, ["conversation"], ["conversations"], qk.projects, ["search"], qk.stats] as const;

/** After a live batch commits: inventory only, no analysis. */
export function refreshAfterLiveBatch(qc: QueryClient) {
  invalidate(qc, INVENTORY_KEYS, KEEP_IN_FLIGHT);
}

/**
 * After classification published results (provisional previews mid-run, or the final pass), whoever ran it. A fetch
 * in flight may have started before the publish, so it is cancelled and repeated rather than counted as the refresh.
 */
export function refreshAfterClassification(qc: QueryClient) {
  invalidate(qc, CLASSIFICATION_KEYS);
}

/** After the live step ends (final snapshot and verification), whoever ran it, CLI included. */
export function refreshAfterLiveRun(qc: QueryClient) {
  invalidate(qc, [...INVENTORY_KEYS, ...VERIFICATION_KEYS, qk.jobs], KEEP_IN_FLIGHT);
}

const refreshedJobs = new WeakMap<QueryClient, Set<string>>();

/**
 * After a live sync, scheduled sync or probe job ends (success or failure), once per job id per client.
 * Any sync job refreshes inventory, analysis and verification: a failed one may still have committed batches.
 */
export function refreshAfterLiveSyncJob(qc: QueryClient, job: Pick<Job, "id" | "kind" | "result">) {
  const seen = refreshedJobs.get(qc) ?? new Set<string>();
  refreshedJobs.set(qc, seen);
  if (seen.has(job.id)) return;
  seen.add(job.id);
  invalidate(qc, [qk.liveSync, qk.status, qk.jobs]);
  if (!liveSyncRunOf(job)?.import_id && job.kind !== "chatgpt_sync" && job.kind !== "sync") return;
  invalidate(qc, [...INVENTORY_KEYS, ...ANALYSIS_KEYS, ...VERIFICATION_KEYS]);
}

const lastRunKey = (s: LiveSyncStatus) => (s.last_run ? `${s.last_run.started_at}|${s.last_run.finished_at ?? ""}|${s.last_run.status}` : "");

/**
 * Mounted once in the app shell: polls the live sync status for every page, refreshes the inventory once per new
 * committed batch (keyed on run id and batch count, never on heartbeats or per-detail counts), refreshes every view of
 * a classification when the classification revision changes (previews mid-run, and the final pass of any run, CLI
 * included), refreshes inventory and verification when a run ends (marker cleared or replaced, or a changed
 * `last_run` for a run too short to see), and follows a job-backed run to its end so analysis refreshes even if
 * nobody stays on the Import page.
 */
export function useLiveSyncWatch() {
  const status = useLiveSyncStatus();
  const qc = useQueryClient();
  const data = status.data;
  const running = data?.running ?? null;
  const runId = running?.run_id ?? null;
  const batches = running?.batches_committed ?? 0;
  const runKey = data ? lastRunKey(data) : null;
  // `undefined` before the first status and from older servers, which never change it.
  const revision = data?.classification_revision;

  const seenRevision = useRef<{ value: string | null } | null>(null);
  useEffect(() => {
    if (revision === undefined) return;
    const prev = seenRevision.current;
    seenRevision.current = { value: revision };
    // The first value is the baseline the pages just loaded with.
    if (prev && prev.value !== revision) refreshAfterClassification(qc);
  }, [revision, qc]);

  const seenBatch = useRef<{ runId: string | null; batches: number }>({ runId: null, batches: 0 });
  useEffect(() => {
    if (!runId) return;
    const prev = seenBatch.current;
    const before = prev.runId === runId ? prev.batches : 0;
    seenBatch.current = { runId, batches };
    if (batches > before) refreshAfterLiveBatch(qc);
  }, [runId, batches, qc]);

  const seenEnd = useRef<{ runId: string | null; runKey: string | null } | null>(null);
  useEffect(() => {
    if (runKey === null) return; // no status yet
    const prev = seenEnd.current;
    seenEnd.current = { runId, runKey };
    if (!prev) return;
    const runEnded = prev.runId !== null && prev.runId !== runId;
    if (runEnded || prev.runKey !== runKey) refreshAfterLiveRun(qc);
  }, [runId, runKey, qc]);

  // Follow the job behind a run through its pipeline. Its own poll starts once the live step is over, and stops
  // (the id is dropped) once its end has been refreshed, so a later CLI run's end does not re-read it.
  const [jobId, setJobId] = useState<string | null>(null);
  const runJobId = running?.job_id ?? null;
  useEffect(() => {
    if (runJobId) setJobId(runJobId);
  }, [runJobId]);
  const job = useJob(jobId, !running, FOLLOW_JOB_MS).data;
  const doneJob = job && !isJobActive(job) ? job : null;
  useEffect(() => {
    if (!doneJob) return;
    refreshAfterLiveSyncJob(qc, doneJob);
    setJobId((id) => (id === doneJob.id ? null : id));
  }, [doneJob, qc]);

  return status;
}

/** The run summary in a finished `chatgpt_sync` job's result, if it has one. */
export function liveSyncRunOf(job: Pick<Job, "result"> | undefined): RunSummary | null {
  const r = job?.result;
  if (!r || typeof r !== "object" || !("live_sync" in r)) return null;
  const run = (r as { live_sync: unknown }).live_sync;
  return run && typeof run === "object" ? (run as RunSummary) : null;
}

/**
 * Poll a live sync or probe job. When it ends (success or failure) the live sync state and /status refresh; a sync job
 * also refreshes inventory, analysis and plan verification (batches refresh the inventory as they land, see
 * {@link useLiveSyncWatch}). `enabled: false` pauses the poll (the status already covers the job's live step).
 */
export function useLiveSyncJob(id: string | null | undefined, enabled = true) {
  const job = useJob(id, enabled);
  const qc = useQueryClient();
  const j = job.data;
  const doneJob = j && !isJobActive(j) ? j : null;

  useEffect(() => {
    if (doneJob) refreshAfterLiveSyncJob(qc, doneJob);
  }, [doneJob, qc]);

  return job;
}

function useLiveSyncMutation<T>(fn: (arg: T) => Promise<{ job_id: string }>) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: fn,
    // A started run shows up in the status before its first poll tick.
    onSuccess: () => invalidate(qc, [qk.jobs, qk.liveSync]),
    // 409 (disabled, no credential) and 429 (cooldown) mean our view of the state is stale.
    onError: (e) => {
      if (!isApiError(e) || (e.status !== 409 && e.status !== 429)) return;
      for (const key of [qk.liveSync, qk.status]) void qc.invalidateQueries({ queryKey: key });
    },
  });
}

export function useStartLiveSync() {
  const api = useApi();
  return useLiveSyncMutation<void>(() => api.startLiveSync());
}

export function useStartLiveSyncProbe() {
  const api = useApi();
  return useLiveSyncMutation<AuthMode>((mode) => api.startLiveSyncProbe(mode));
}

export function useImports() {
  const api = useApi();
  return useQuery({ queryKey: qk.imports, queryFn: () => api.listImports() });
}

export function useProjects() {
  const api = useApi();
  return useQuery({ queryKey: qk.projects, queryFn: () => api.listProjects() });
}

export function useProject(id: string) {
  const api = useApi();
  return useQuery({ queryKey: qk.project(id), queryFn: () => api.getProject(id) });
}

export function useConversations(q: ConversationQuery) {
  const api = useApi();
  return useQuery({ queryKey: qk.conversations(q), queryFn: () => api.listConversations(q), placeholderData: keepPreviousData });
}

export function useConversation(id: string) {
  const api = useApi();
  return useQuery({ queryKey: qk.conversation(id), queryFn: () => api.getConversation(id) });
}

export function useSearch(q: string) {
  const api = useApi();
  const term = q.trim();
  return useQuery({
    queryKey: qk.search(term),
    queryFn: () => api.search(term, 8),
    enabled: term.length >= 2,
    placeholderData: keepPreviousData,
    staleTime: 30_000,
  });
}

export function useNames() {
  const api = useApi();
  return useQuery({ queryKey: qk.names, queryFn: () => api.listNames() });
}

export function useOverlaps() {
  const api = useApi();
  return useQuery({ queryKey: qk.overlaps, queryFn: () => api.listOverlaps() });
}

export function useReviewQueue() {
  const api = useApi();
  return useQuery({ queryKey: qk.review, queryFn: () => api.listReview(200, 0) });
}

export function usePlans() {
  const api = useApi();
  return useQuery({ queryKey: qk.plans, queryFn: () => api.listPlans() });
}

export function usePlan(id: string | null | undefined) {
  const api = useApi();
  return useQuery({ queryKey: qk.plan(id ?? ""), queryFn: () => api.getPlan(id as string), enabled: Boolean(id) });
}

export function useOperations(limit: number, offset: number) {
  const api = useApi();
  return useQuery({ queryKey: qk.operations(limit, offset), queryFn: () => api.listOperations(limit, offset), placeholderData: keepPreviousData });
}

export function useAudit(q: { limit: number; offset: number; action?: string }) {
  const api = useApi();
  return useQuery({ queryKey: qk.audit(q), queryFn: () => api.listAudit(q), placeholderData: keepPreviousData });
}

export function useCalibration() {
  const api = useApi();
  return useQuery({ queryKey: qk.calibration, queryFn: () => api.getCalibration() });
}

export function useSettings() {
  const api = useApi();
  return useQuery({ queryKey: qk.settings, queryFn: () => api.getSettings() });
}

// ------------------------------------------------------------------ mutations

export function useRunPipeline() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.runPipeline({ only_changed: true }),
    onSuccess: () => qc.invalidateQueries({ queryKey: qk.jobs }),
  });
}

export function useCreatePlan() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.createPlan(),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: qk.plans });
      void qc.invalidateQueries({ queryKey: qk.stats });
    },
  });
}

export function useSubmitMetadata() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (entries: ProjectMetadataEntry[]) => api.submitProjectMetadata(entries),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: qk.projects });
      void qc.invalidateQueries({ queryKey: qk.stats });
    },
  });
}

export function usePatchProject(id: string) {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (patch: ProjectPatch) => api.patchProject(id, patch),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: qk.projects });
      void qc.invalidateQueries({ queryKey: qk.stats });
    },
  });
}

export function useSubmitReview() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ conversationId, req }: { conversationId: string; req: ReviewRequest }) => api.submitReview(conversationId, req),
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: qk.stats });
      void qc.invalidateQueries({ queryKey: qk.calibration });
    },
  });
}

export function useUpdateSettings() {
  const api = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (u: SettingsUpdate) => api.updateSettings(u),
    onSuccess: (data) => {
      qc.setQueryData(qk.settings, data);
      void qc.invalidateQueries({ queryKey: qk.status });
    },
  });
}
