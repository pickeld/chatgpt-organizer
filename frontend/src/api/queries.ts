/**
 * TanStack Query hooks over the Api. Query keys are centralised so mutations can invalidate precisely.
 */
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

import { useApi } from "./context";
import { isApiError } from "./errors";
import type { AuthMode, ConversationQuery, Job, ProjectMetadataEntry, ProjectPatch, ReviewRequest, RunSummary, SettingsUpdate } from "./types";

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
export function useJob(id: string | null | undefined) {
  const api = useApi();
  return useQuery({
    queryKey: qk.job(id ?? ""),
    queryFn: () => api.getJob(id as string),
    enabled: Boolean(id),
    refetchInterval: (q) => (q.state.data && !isJobActive(q.state.data) ? false : 1000),
  });
}

export function useLiveSyncStatus() {
  const api = useApi();
  return useQuery({ queryKey: qk.liveSync, queryFn: () => api.liveSyncStatus(), refetchInterval: 60_000 });
}

/** The run summary in a finished `chatgpt_sync` job's result, if it has one. */
export function liveSyncRunOf(job: Pick<Job, "result"> | undefined): RunSummary | null {
  const r = job?.result;
  if (!r || typeof r !== "object" || !("live_sync" in r)) return null;
  const run = (r as { live_sync: unknown }).live_sync;
  return run && typeof run === "object" ? (run as RunSummary) : null;
}

/**
 * Poll a live sync or probe job. When it ends (success or failure) the live sync state and /status refresh; when the
 * sync landed an import, the inventory and analysis queries refresh too.
 */
export function useLiveSyncJob(id: string | null | undefined) {
  const job = useJob(id);
  const qc = useQueryClient();
  const j = job.data;
  const doneId = j && !isJobActive(j) ? j.id : null;
  const landedImport = doneId ? (liveSyncRunOf(j)?.import_id ?? null) : null;

  useEffect(() => {
    if (!doneId) return;
    for (const key of [qk.liveSync, qk.status, qk.jobs]) void qc.invalidateQueries({ queryKey: key });
    // A failed sync job can still have committed an import (e.g. pipeline_failed), so any finished sync refreshes inventory.
    if (!landedImport && j?.kind !== "chatgpt_sync") return;
    for (const key of [qk.imports, qk.projects, qk.stats, qk.review, qk.names, qk.overlaps]) void qc.invalidateQueries({ queryKey: key });
    // Imports also verify marked plan items against the new snapshot.
    for (const key of [["conversations"], ["plans"], ["operations"], ["audit"]]) void qc.invalidateQueries({ queryKey: key });
  }, [doneId, landedImport, j?.kind, qc]);

  return job;
}

function useLiveSyncMutation<T>(fn: (arg: T) => Promise<{ job_id: string }>) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: fn,
    onSuccess: () => qc.invalidateQueries({ queryKey: qk.jobs }),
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
