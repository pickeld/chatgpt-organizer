import { Bot, CalendarClock, CloudDownload, Database, Gauge, PenTool, Upload } from "lucide-react";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";

import { useLiveSyncStatus } from "@/api/queries";
import type { LiveSyncStatus, Status } from "@/api/types";
import { Badge } from "@/components/ui/badge";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { fmtCount, fmtDateTime, fmtRelative, humanize } from "@/lib/format";
import { issueHint, issueLabel, liveProgressText, liveRunLabel, liveSyncBadge } from "@/lib/liveSync";

function Row({ icon, title, children, badge }: { icon: ReactNode; title: string; children: ReactNode; badge?: ReactNode }) {
  return (
    <div className="flex gap-3 py-3 first:pt-0 last:pb-0">
      <div className="mt-0.5 text-muted-foreground [&_svg]:size-4" aria-hidden="true">
        {icon}
      </div>
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-sm font-medium">{title}</p>
          {badge}
        </div>
        <div className="space-y-0.5 text-xs text-muted-foreground">{children}</div>
      </div>
    </div>
  );
}

const yes = (b: boolean, on = "on", off = "off") => (b ? on : off);

/** The shell's 2 s live sync query when it has data (no extra request), else the 60 s /api/status copy. */
function LiveSyncRow({ fallback }: { fallback: LiveSyncStatus | undefined }) {
  const polled = useLiveSyncStatus().data;
  const live = polled ?? fallback;
  if (!live) return null;
  const badge = liveSyncBadge(live);
  const run = live.last_run;
  return (
    <Row icon={<CloudDownload />} title="Live sync" badge={<Badge variant={badge.variant}>{badge.label}</Badge>}>
      {live.running && (
        <p className="text-foreground" data-testid="status-live-running">
          {liveRunLabel(live.running)} running now · {liveProgressText(live.running)}
        </p>
      )}
      {!live.enabled ? (
        <p>Read-only ChatGPT reader is off; imports come from export uploads only.</p>
      ) : run ? (
        <p title={fmtDateTime(run.started_at)}>
          {live.running ? "Previous attempt" : "Last attempt"} {fmtRelative(run.started_at)} · {fmtCount(run.conversations_seen)} conversations seen ·{" "}
          {run.inventory_complete ? "complete inventory" : "partial inventory"}
        </p>
      ) : (
        <p>{live.configured ? "Configured; no run yet." : "Enabled, but no credential is provisioned."}</p>
      )}
      {run?.issue && run.issue.code !== "coverage_unverified" && (
        <p>
          {issueLabel(run.issue.code)}: {issueHint(run.issue, live.retry_at)}
        </p>
      )}
      <Link to="/import" className="inline-block text-primary hover:underline">
        Open live sync
      </Link>
    </Row>
  );
}

/** System status: LLM, embeddings, calibration gate, write adapter, scheduler, live sync, last import (from /api/status; the live sync row prefers the live sync status the shell polls). */
export function StatusPanel({ status }: { status: Status }) {
  const { llm, embeddings, calibration_gate: gate, write_adapter: wa, scheduler, last_import } = status;
  return (
    <div className="divide-y">
      <Row
        icon={<Bot />}
        title="Language model"
        badge={llm.configured ? <Badge variant="success">Configured</Badge> : <Badge variant="warning">Offline heuristic mode</Badge>}
      >
        <p>
          {humanize(llm.provider)} · <span className="font-mono">{llm.model || "—"}</span>
          {llm.verifier_model ? (
            <>
              {" "}· verifier <span className="font-mono">{llm.verifier_model}</span>
            </>
          ) : null}
        </p>
        <p>
          Redaction {yes(llm.redaction)} · tracing {yes(llm.tracing)} · {llm.sends_data_off_host ? "sends redacted text off-host" : "nothing leaves this server"}
        </p>
      </Row>
      <Row icon={<Database />} title="Embeddings" badge={<Badge variant={embeddings.local ? "secondary" : "info"}>{embeddings.local ? "Local" : "Off-host"}</Badge>}>
        <p className="font-mono">{embeddings.model_id ?? "—"}</p>
      </Row>
      <Row
        icon={<Gauge />}
        title="Calibration gate"
        badge={gate.open ? <Badge variant="success">Open</Badge> : <Badge variant="warning">Closed</Badge>}
      >
        {gate.open ? (
          <p>Calibrated confidence is validated; auto-move may be eligible.</p>
        ) : (
          <>
            <p>Auto-move stays disabled until held-out evaluation passes:</p>
            <ul className="list-disc space-y-0.5 pl-4">
              {gate.reasons.map((r) => (
                <li key={r}>{r}</li>
              ))}
            </ul>
            <Link to="/calibration" className="inline-block text-primary hover:underline">
              How to open it
            </Link>
          </>
        )}
      </Row>
      <Row
        icon={<PenTool />}
        title="Write adapter"
        badge={wa.enabled && !wa.kill_switch ? <Badge variant="destructive">Enabled</Badge> : <Badge variant="secondary">Manual</Badge>}
      >
        <p>
          <span className="font-mono">{wa.name}</span> · kill switch {yes(wa.kill_switch, "engaged", "released")}
        </p>
        {wa.reason && <p>{wa.reason}</p>}
        <p>
          Can:{" "}
          {Object.entries(wa.capabilities)
            .filter(([, v]) => v)
            .map(([k]) => humanize(k).toLowerCase())
            .join(", ") || "nothing"}
        </p>
      </Row>
      <Row icon={<CalendarClock />} title="Scheduler" badge={<Badge variant={scheduler.enabled ? "secondary" : "outline"}>{scheduler.enabled ? `Every ${scheduler.interval_minutes ?? "—"} min` : "Off"}</Badge>}>
        <p title={scheduler.enabled && scheduler.next_run ? fmtDateTime(scheduler.next_run) : undefined}>
          Next run {scheduler.enabled ? fmtRelative(scheduler.next_run) : "—"}
          {scheduler.enabled && scheduler.next_run && scheduler.next_run_reason === "catch_up" ? " (catch-up)" : ""}
        </p>
        <p>
          Last run {fmtRelative(scheduler.last_run?.at)}
          {scheduler.last_run?.status ? ` · ${scheduler.last_run.status}` : ""}
        </p>
      </Row>
      <LiveSyncRow fallback={status.live_sync} />
      <Row icon={<Upload />} title="Last import">
        {last_import ? (
          <p title={fmtDateTime(last_import.imported_at)}>
            <bdi className="font-mono">{last_import.source_name}</bdi> · {fmtRelative(last_import.imported_at)} · {last_import.status}
          </p>
        ) : (
          <p>
            No export imported yet.{" "}
            <Link to="/import" className="text-primary hover:underline">
              Import one
            </Link>
          </p>
        )}
      </Row>
    </div>
  );
}

/** Shown when no LLM is configured: what offline heuristic mode means. */
export function OfflineModeNotice({ status }: { status: Status | undefined }) {
  if (!status || status.llm.configured) return null;
  return (
    <Alert variant="info">
      <Bot />
      <div>
        <AlertTitle>Offline heuristic mode</AlertTitle>
        <AlertDescription>
          No language model is configured, so summaries, profiles and classifications use local heuristics and embeddings only.
          Independent verification is skipped, so fewer conversations reach the review threshold and none can auto-move. Nothing is sent
          off this server. Configure <code className="font-mono text-xs">ORGANIZER_LLM_API_KEY</code> to enable LLM classification.
        </AlertDescription>
      </div>
    </Alert>
  );
}
