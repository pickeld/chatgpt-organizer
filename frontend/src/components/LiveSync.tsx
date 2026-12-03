import { CheckCircle2, CircleDashed, CloudDownload, Loader2, PlugZap, RefreshCw, ShieldCheck, TriangleAlert, XCircle } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { errorMessage, isApiError, parseRetryAfter } from "@/api/errors";
import { isJobActive, liveSyncRunOf, useLiveSyncJob, useLiveSyncStatus, useStartLiveSync, useStartLiveSyncProbe, useStatus } from "@/api/queries";
import {
  AUTH_MODES,
  type AuthMode,
  type Job,
  type LiveSyncIssueCode,
  type LiveSyncProgress,
  type LiveSyncStatus,
  PROBE_OPERATIONS,
  type ProbeReport,
  type ProbeRow,
  type RunSummary,
} from "@/api/types";
import { JobStatusIcon } from "@/components/JobProgress";
import { Section } from "@/components/PageHeader";
import { ErrorState } from "@/components/states";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { fmtCount, fmtDateTime, fmtRelative } from "@/lib/format";
import { stageLabel } from "@/lib/labels";
import {
  authModeLabel,
  batchNote,
  classifiesLive,
  coolingDown,
  detailsText,
  DISABLED_HINT,
  PAUSED_HINT,
  ISSUE_META,
  issueHint,
  issueLabel,
  keptText,
  LIVE_STAGE_LABELS,
  liveAnnouncement,
  liveCountsText,
  liveEndAnnouncement,
  liveProgressFraction,
  liveRunLabel,
  liveStageLabel,
  liveSyncBadge,
  nextRunText,
  operationLabel,
  probeReasonLabel,
  retryText,
  syncBlockedReason,
} from "@/lib/liveSync";
import { cn } from "@/lib/utils";

const COOLDOWN_NOTE_ID = "live-sync-cooldown";
const RUNNING_NOTE_ID = "live-sync-running";
/** Issues that are not a stop, so "imported before the run stopped" would be wrong. */
const NOT_A_STOP: ReadonlySet<LiveSyncIssueCode> = new Set(["coverage_unverified", "pipeline_failed", "credential_echo", "busy"]);

export function LiveSyncBadge({ status }: { status: LiveSyncStatus }) {
  const b = liveSyncBadge(status);
  return (
    <Badge variant={b.variant} data-testid="live-sync-badge">
      {b.label}
    </Badge>
  );
}

function startErrorToast(e: unknown, what: string) {
  if (isApiError(e) && e.status === 429) {
    const at = parseRetryAfter(e.retryAfter);
    toast.warning("ChatGPT asked for a cooldown", { description: at ? `Retry after ${retryText(at)}.` : errorMessage(e) });
  } else if (isApiError(e) && e.status === 409) {
    toast.error(`${what} is not available`, { description: errorMessage(e) });
  } else {
    toast.error(`Could not start ${what.toLowerCase()}`, { description: errorMessage(e) });
  }
}

function syncDoneToast(job: Job) {
  if (job.status === "failed") {
    toast.error("Live sync failed", { description: job.error ?? "See the live sync card for the reason." });
    return;
  }
  const run = liveSyncRunOf(job);
  const imported = typeof run?.conversations_imported === "number" ? `, ${fmtCount(run.conversations_imported)} imported` : "";
  const counts = run ? `${fmtCount(run.conversations_seen)} conversations seen, ${fmtCount(run.details_fetched)} read in full${imported}.` : undefined;
  if (!run || run.status === "succeeded") toast.success("Live sync finished", { description: counts });
  else if (run.status === "partial") toast.warning("Live sync finished with gaps", { description: run.issue ? `${issueLabel(run.issue.code)}. ${counts ?? ""}` : counts });
  else toast.error(run.status === "busy" ? "Live sync was busy" : "Live sync failed", { description: run.issue ? issueLabel(run.issue.code) : undefined });
}

function probeDoneToast(job: Job) {
  if (job.status === "failed") {
    toast.error("Connection check failed", { description: job.error ?? undefined });
    return;
  }
  const report = (job.result as { probe?: ProbeReport } | null)?.probe;
  const failed = report?.rows.filter((r) => r.ok === false).length ?? 0;
  if (failed) toast.warning(`Connection check: ${failed} check${failed === 1 ? "" : "s"} failed`, { description: "See the verification matrix." });
  else toast.success("Connection check finished", { description: "See the verification matrix." });
}

/** Toast once when a polled job ends. */
function useDoneToast(job: Job | undefined, notify: (j: Job) => void) {
  const told = useRef(new Set<string>());
  useEffect(() => {
    if (!job || isJobActive(job) || told.current.has(job.id)) return;
    told.current.add(job.id);
    notify(job);
  }, [job, notify]);
}

/** A sync job's live stages read as the run line does; the rest (inbox, pipeline, probe) use the job labels. */
function jobStageLabel(job: Job): string {
  const live = (job.kind === "chatgpt_sync" || job.kind === "sync") && job.stage !== null && job.stage in LIVE_STAGE_LABELS;
  return live ? liveStageLabel(job.stage) : stageLabel(job.stage);
}

function jobState(job: Job): string {
  if (isJobActive(job)) return jobStageLabel(job);
  return job.status === "failed" ? "Failed" : "Finished";
}

/** The message can carry per-detail counts; only the stage or outcome is announced. */
const jobAnnouncement = (job: Job, label: string) => `${label}: ${jobState(job).toLowerCase()}.`;

function JobLine({ job, label }: { job: Job; label: string }) {
  const state = jobState(job);
  return (
    <div className="space-y-1.5 rounded-lg border p-3" data-testid="live-sync-job">
      <div className="flex items-center gap-2 text-sm">
        <JobStatusIcon status={job.status} />
        <span className="font-medium">{label}</span>
        <span className="truncate text-muted-foreground">· {state}</span>
        <span className="tabular ml-auto text-xs text-muted-foreground">{Math.round(job.progress * 100)}%</span>
      </div>
      <Progress
        value={job.progress * 100}
        aria-label={`${label} progress`}
        indicatorClassName={job.status === "failed" ? "bg-destructive" : job.status === "succeeded" ? "bg-success" : undefined}
      />
      {job.error ? (
        <p className="text-xs text-destructive">{job.error}</p>
      ) : (
        job.message && <p className="text-xs text-muted-foreground">{job.message}</p>
      )}
    </div>
  );
}

/** Who started a run this card is not following. Sync now may be this tab's own run after navigating back, so it is not called "another tab". */
function StartedBy({ run }: { run: LiveSyncProgress }) {
  const minutes = useStatus().data?.scheduler.interval_minutes;
  const when = fmtRelative(run.started_at);
  if (run.job_kind === "sync") return <>{`Started by the schedule${minutes ? ` (every ${fmtCount(minutes)} min)` : ""} ${when}. `}</>;
  if (run.job_kind === null) return <>{`Started from the command line (organizer sync) ${when}. `}</>;
  return <>{`Started with Sync now ${when}. `}</>;
}

/** The live read/import step in progress, from the status (so it also shows runs this card did not start). */
function RunLine({ run, own, note }: { run: LiveSyncProgress; own: boolean; note: string }) {
  const label = own ? "Live sync" : liveRunLabel(run);
  const fraction = liveProgressFraction(run);
  const stage = liveStageLabel(run.stage);
  const counts = liveCountsText(run);
  return (
    <div id={RUNNING_NOTE_ID} className="space-y-1.5 rounded-lg border p-3" data-testid={own ? "live-sync-job" : "live-sync-run"}>
      <div className="flex items-center gap-2 text-sm">
        <JobStatusIcon status="running" />
        <span className="font-medium">{label}</span>
        <span className="truncate text-muted-foreground">· {stage}</span>
        {/* "of details": the job's own percentage, shown after the live step, also covers the pipeline. */}
        {fraction !== null && <span className="tabular ml-auto whitespace-nowrap text-xs text-muted-foreground">{Math.round(fraction * 100)}% of details</span>}
      </div>
      <Progress
        value={fraction === null ? null : fraction * 100}
        aria-label={`${label} progress`}
        aria-valuetext={fraction === null ? stage : detailsText(run)}
      />
      {counts && <p className="tabular text-xs text-muted-foreground" data-testid="live-sync-counts">{counts}</p>}
      <p className="text-xs text-muted-foreground">
        {!own && <StartedBy run={run} />}
        {note}
      </p>
    </div>
  );
}

function Metric({ label, value, title }: { label: string; value: string; title?: string }) {
  return (
    <div className="rounded-lg bg-muted/50 px-3 py-2" title={title}>
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="tabular font-semibold">{value}</dd>
    </div>
  );
}

function LastRun({ run, retryAt, previous }: { run: RunSummary; retryAt: string | null; previous: boolean }) {
  const issue = run.issue;
  // The snapshot decides what the inventory proves; an import id alone can mean batches landed before a failure.
  const published = Boolean(run.snapshot_id);
  // `credential_echo` outranks `budget_exhausted`, so a budget stop that also skipped an echoing chat shows no kept line.
  const kept = run.import_id && run.status !== "succeeded" && issue && !NOT_A_STOP.has(issue.code) ? keptText(run.conversations_imported) : null;
  return (
    <div className="space-y-3" data-testid="live-sync-last-run">
      {previous && <h4 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Previous attempt</h4>}
      <dl className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
        <Metric label={previous ? "Started" : "Last attempt"} value={fmtRelative(run.started_at)} title={fmtDateTime(run.started_at)} />
        <Metric label="Conversations seen" value={fmtCount(run.conversations_seen)} />
        <Metric label="Read in full" value={fmtCount(run.details_fetched)} />
        <Metric label="Imported" value={fmtCount(run.conversations_imported)} title="Conversations committed in batches by this run" />
        <Metric label="Projects seen" value={fmtCount(run.projects_seen)} />
        <Metric label="Requests" value={fmtCount(run.requests)} />
      </dl>
      {published &&
        (run.inventory_complete ? (
          <Alert variant="success">
            <CheckCircle2 />
            <div>
              <AlertTitle>Complete inventory</AlertTitle>
              <AlertDescription>This run proved it read the main list, the archive and every project, so chats it did not see can be marked missing.</AlertDescription>
            </div>
          </Alert>
        ) : (
          <Alert variant="warning">
            <TriangleAlert />
            <div>
              <AlertTitle>Partial inventory</AlertTitle>
              <AlertDescription>
                This run did not prove it saw every chat{issue?.operation ? ` (${operationLabel(issue.operation).toLowerCase()} unverified)` : ""}. Chats it did not see
                keep what earlier imports recorded: nothing is marked missing, moved or deleted, and plan items are verified only against what this
                run actually saw.
              </AlertDescription>
            </div>
          </Alert>
        ))}
      {issue && issue.code !== "coverage_unverified" && (
        <Alert variant={ISSUE_META[issue.code]?.variant === "destructive" ? "destructive" : "warning"} data-testid="live-sync-issue">
          <XCircle />
          <div>
            <AlertTitle>{issueLabel(issue.code)}</AlertTitle>
            <AlertDescription>
              <p id={issue.code === "rate_limited" ? COOLDOWN_NOTE_ID : undefined}>{issueHint(issue, retryAt)}</p>
              {kept && <p data-testid="live-sync-kept">{kept}</p>}
              <p className="text-xs">
                {[issue.operation && `During: ${operationLabel(issue.operation).toLowerCase()}`, issue.http_status && `HTTP ${issue.http_status}`]
                  .filter(Boolean)
                  .join(" · ")}
              </p>
            </AlertDescription>
          </div>
        </Alert>
      )}
    </div>
  );
}

function ProbeCell({ row }: { row: ProbeRow | undefined }) {
  if (!row) return <span className="text-muted-foreground">—</span>;
  const reason = probeReasonLabel(row.reason);
  const http = row.http_status ? `HTTP ${row.http_status}` : null;
  if (row.ok === null) {
    return (
      <span className="inline-flex items-center gap-1.5 text-muted-foreground">
        <CircleDashed className="size-4 shrink-0" aria-hidden="true" />
        Not attempted{reason ? ` · ${reason}` : ""}
      </span>
    );
  }
  const shapeNote = row.ok && row.schema_ok === false ? "unexpected shape" : row.ok && row.schema_ok === null ? "shape not checked" : null;
  const parts = [row.ok ? "OK" : "Failed", http, shapeNote, !row.ok ? reason : null];
  return (
    <span className="inline-flex items-center gap-1.5">
      {row.ok ? (
        <CheckCircle2 className={cn("size-4 shrink-0", row.schema_ok === true ? "text-success" : "text-warning")} aria-hidden="true" />
      ) : (
        <XCircle className="size-4 shrink-0 text-destructive" aria-hidden="true" />
      )}
      <span>{parts.filter(Boolean).join(" · ")}</span>
      {row.auth_mode_used === "cookie_exchange" && <span className="text-xs text-muted-foreground">(cookie exchange)</span>}
    </span>
  );
}

/** The sanitized per-auth-mode probe receipts side by side. */
export function ProbeMatrix({ lastProbe }: { lastProbe: LiveSyncStatus["last_probe"] }) {
  const reports = AUTH_MODES.map((m) => [m, lastProbe?.[m] ?? null] as const);
  if (reports.every(([, r]) => !r)) return null;
  return (
    <div className="space-y-2" data-testid="probe-matrix">
      <h4 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Verification matrix</h4>
      <div className="rounded-lg border">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Check</TableHead>
              {reports.map(([m, r]) => (
                <TableHead key={m}>
                  {authModeLabel(m)}
                  <span className="block text-xs font-normal text-muted-foreground" title={r ? fmtDateTime(r.checked_at) : undefined}>
                    {r ? `checked ${fmtRelative(r.checked_at)}` : "not checked"}
                  </span>
                </TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {PROBE_OPERATIONS.map((op) => (
              <TableRow key={op}>
                <TableCell className="whitespace-nowrap font-medium">{operationLabel(op)}</TableCell>
                {reports.map(([m, r]) => (
                  <TableCell key={m} className="text-sm">
                    {r ? <ProbeCell row={r.rows.find((x) => x.operation === op)} /> : <span className="text-muted-foreground">—</span>}
                  </TableCell>
                ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
      <p className="text-xs text-muted-foreground">
        Each check reads at most one first page. A working first page does not prove full coverage, and a session-context success without a
        bearer-only comparison does not prove cookies are required. Receipts keep no ids, titles, bodies or email.
      </p>
    </div>
  );
}

function LiveSyncBody({ status }: { status: LiveSyncStatus }) {
  const [syncJobId, setSyncJobId] = useState<string | null>(null);
  const [probeJobId, setProbeJobId] = useState<string | null>(null);
  const [mode, setMode] = useState<AuthMode | null>(null);
  // Whoever started it (this card, another tab, the scheduler or the CLI). Older servers omit it: the own job still shows.
  const running = status.running ?? null;
  const ownRun = Boolean(running && syncJobId && running.job_id === syncJobId);
  // During our own live step the status already carries its progress, so the job is polled before and after it only.
  const syncJob = useLiveSyncJob(syncJobId, !ownRun);
  const probeJob = useLiveSyncJob(probeJobId);
  const startSync = useStartLiveSync();
  const startProbe = useStartLiveSyncProbe();
  useDoneToast(syncJob.data, syncDoneToast);
  useDoneToast(probeJob.data, probeDoneToast);

  // Re-enable the actions when a cooldown ends, even if the polled state does not change.
  const [, setTick] = useState(0);
  useEffect(() => {
    const ms = status.retry_at ? Date.parse(status.retry_at) - Date.now() : NaN;
    if (!(ms > 0)) return;
    const t = setTimeout(() => setTick((n) => n + 1), Math.min(ms + 500, 2 ** 31 - 1));
    return () => clearTimeout(t);
  }, [status.retry_at]);

  const probeModes = status.probe_modes ?? [];
  const probeMode: AuthMode | null =
    mode && probeModes.includes(mode) ? mode : probeModes.includes(status.auth_mode) ? status.auth_mode : (probeModes[0] ?? null);
  const cooling = coolingDown(status);
  const run = status.last_run;
  const syncJobActive = isJobActive(syncJob.data);
  // With no `running` (before or after its live step, or an older server), our active job's summary is the one that began after it was queued.
  const runIsOwn = Boolean(run && syncJob.data && Date.parse(run.started_at) >= Date.parse(syncJob.data.created_at));
  const previous = Boolean(running) || (syncJobActive && !runIsOwn);

  // A run we watched but did not follow ends silently otherwise: its line just goes away.
  const [endedRun, setEndedRun] = useState<LiveSyncProgress | null>(null);
  const lastRunning = useRef<LiveSyncProgress | null>(null);
  useEffect(() => {
    const prev = lastRunning.current;
    lastRunning.current = running;
    if (prev && prev.run_id !== running?.run_id && !(prev.job_id && prev.job_id === syncJobId)) setEndedRun(prev);
  }, [running, syncJobId]);
  const syncAnnouncement = running
    ? liveAnnouncement(running)
    : syncJob.data && syncJobActive
      ? jobAnnouncement(syncJob.data, "Live sync")
      : endedRun
        ? liveEndAnnouncement(endedRun, run)
        : syncJob.data
          ? jobAnnouncement(syncJob.data, "Live sync")
          : "";
  // Off or unconfigured; a cooldown is explained by its own note (or the rate-limit issue it came from).
  const blocked = !status.enabled || !status.configured ? syncBlockedReason(status) : null;
  const syncing = startSync.isPending || syncJobActive || Boolean(running);
  const probing = startProbe.isPending || isJobActive(probeJob.data);
  const cooldownInIssue = cooling && run?.issue?.code === "rate_limited";
  const busyNote = running ? RUNNING_NOTE_ID : undefined;
  const syncNote = blocked ? "sync-blocked" : cooling ? COOLDOWN_NOTE_ID : busyNote;
  const probeNote = !probeMode ? "probe-blocked" : cooling ? COOLDOWN_NOTE_ID : busyNote;
  const note = batchNote(classifiesLive(status));
  // A run in progress makes the checkpoint's backlog stale, and its own line says what it is doing.
  const nextRun = running ? null : nextRunText(status);

  const onSync = () =>
    startSync.mutate(undefined, {
      onSuccess: ({ job_id }) => {
        setSyncJobId(job_id);
        setEndedRun(null);
        toast.info("Live sync started", { description: `Reading from ChatGPT. ${note}` });
      },
      onError: (e) => startErrorToast(e, "Live sync"),
    });
  const onProbe = () => {
    if (!probeMode) return;
    startProbe.mutate(probeMode, {
      onSuccess: ({ job_id }) => setProbeJobId(job_id),
      onError: (e) => startErrorToast(e, "Connection check"),
    });
  };

  return (
    <Card>
      <CardHeader className="gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0 space-y-1.5">
          <CardTitle className="flex flex-wrap items-center gap-2">
            <CloudDownload className="size-4" aria-hidden="true" /> ChatGPT live sync
            <LiveSyncBadge status={status} />
            <Badge variant="outline">{authModeLabel(status.auth_mode)}</Badge>
          </CardTitle>
          <CardDescription>
            {run ? (
              <>
                {previous ? "Previous attempt" : "Last attempt"} <span title={fmtDateTime(run.started_at)}>{fmtRelative(run.started_at)}</span>
                {run.finished_at ? ` · took ${Math.max(1, Math.round((Date.parse(run.finished_at) - Date.parse(run.started_at)) / 1000))} s` : ""}
              </>
            ) : status.enabled ? (
              "No live sync has run yet."
            ) : (
              "Optional. The export upload above needs no account credential."
            )}
          </CardDescription>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {probeModes.length > 1 && (
            <Select value={probeMode ?? undefined} onValueChange={(v) => setMode(v as AuthMode)}>
              <SelectTrigger className="h-9 w-[170px]" aria-label="Auth mode to check">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {probeModes.map((m) => (
                  <SelectItem key={m} value={m}>
                    {authModeLabel(m)}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          )}
          <Button variant="outline" onClick={onProbe} disabled={!probeMode || cooling || probing || syncing} aria-describedby={probeNote}>
            {probing ? <Loader2 className="animate-spin" /> : <PlugZap />}
            Check connection
          </Button>
          <Button onClick={onSync} disabled={Boolean(blocked) || cooling || syncing || probing} aria-describedby={syncNote}>
            {syncing ? <Loader2 className="animate-spin" /> : <RefreshCw />}
            Sync now
          </Button>
        </div>
      </CardHeader>
      <CardContent className="space-y-4">
        {/* One region that stays mounted (a region inserted with its text is usually not read): stages, batches and outcomes only. */}
        <p className="sr-only" aria-live="polite" data-testid="live-sync-announcer">
          <span>{syncAnnouncement}</span> <span>{probeJob.data ? jobAnnouncement(probeJob.data, "Connection check") : ""}</span>
        </p>
        {blocked && (
          <Alert variant={status.enabled ? "warning" : "info"}>
            <ShieldCheck />
            <div>
              <AlertTitle>{status.enabled ? "No credential provisioned" : "Live sync is off"}</AlertTitle>
              <AlertDescription>
                <p id="sync-blocked">{blocked}</p>
                {blocked === DISABLED_HINT && (
                  <p>{probeModes.length ? "Check connection still works while it is off." : "Export upload keeps working without it."}</p>
                )}
              </AlertDescription>
            </div>
          </Alert>
        )}
        {!probeMode && (
          <p id="probe-blocked" className="text-xs text-muted-foreground">
            No credential is provisioned for any auth mode, so there is no connection to check.
          </p>
        )}
        {cooling && !cooldownInIssue && status.retry_at && (
          <p id={COOLDOWN_NOTE_ID} className="text-sm text-amber-700 dark:text-amber-300">
            ChatGPT asked for a cooldown. Retry after {retryText(status.retry_at)}.
          </p>
        )}
        {status.paused && (
          <p data-testid="live-sync-paused" className="text-sm text-amber-700 dark:text-amber-300">
            {PAUSED_HINT}
          </p>
        )}
        {nextRun && (
          <p data-testid="live-sync-next-run" className="tabular text-sm text-muted-foreground" title={status.next_run ? fmtDateTime(status.next_run.at) : undefined}>
            {nextRun}
          </p>
        )}
        {/* Our own job's line replaces the run line once the job is seen ended, even if the status still says running. */}
        {running && !(ownRun && syncJob.data && !syncJobActive) && <RunLine run={running} own={ownRun} note={note} />}
        {/* While the run line covers our own job's live step, its job line would only repeat it. */}
        {syncJob.data && !(ownRun && syncJobActive) && <JobLine job={syncJob.data} label="Live sync" />}
        {syncJob.isError && <ErrorState error={syncJob.error} onRetry={() => void syncJob.refetch()} />}
        {probeJob.data && <JobLine job={probeJob.data} label="Connection check" />}
        {probeJob.isError && <ErrorState error={probeJob.error} onRetry={() => void probeJob.refetch()} />}
        {run && <LastRun run={run} retryAt={cooling ? status.retry_at : null} previous={previous} />}
        <ProbeMatrix lastProbe={status.last_probe} />
        <p className="text-xs text-muted-foreground">
          Read-only: live sync never writes to ChatGPT. Moves and renames still go through the reviewed plan, as before, and credentials
          never reach this dashboard. It uses ChatGPT's internal web endpoints, not a supported OpenAI API: they may change without
          notice. Confirm this use is permitted for your account and run Check connection before enabling it.
        </p>
      </CardContent>
    </Card>
  );
}

/** Import page section: status, last run, actions and the probe matrix of the read-only ChatGPT reader. */
export function LiveSyncSection() {
  const status = useLiveSyncStatus();
  return (
    <Section
      title="Live sync"
      description="Optional: read chats straight from ChatGPT with a credential the server owner provisions, and import them like an export."
    >
      {status.data ? (
        // Keep the body (and any running job it tracks) mounted when a background refetch fails.
        <div className="space-y-3">
          {status.isError && <ErrorState error={status.error} onRetry={() => void status.refetch()} />}
          <LiveSyncBody status={status.data} />
        </div>
      ) : status.isError ? (
        <ErrorState error={status.error} onRetry={() => void status.refetch()} />
      ) : (
        <Skeleton className="h-40 rounded-xl" />
      )}
    </Section>
  );
}
