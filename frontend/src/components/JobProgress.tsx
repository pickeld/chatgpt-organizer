import { CheckCircle2, CircleDashed, Loader2, XCircle } from "lucide-react";

import type { Job } from "@/api/types";
import { Progress } from "@/components/ui/progress";
import { fmtRelative, humanize } from "@/lib/format";
import { stageLabel } from "@/lib/labels";
import { cn } from "@/lib/utils";

export function JobStatusIcon({ status, className }: { status: Job["status"]; className?: string }) {
  const cls = cn("size-4 shrink-0", className);
  switch (status) {
    case "succeeded":
      return <CheckCircle2 className={cn(cls, "text-success")} aria-label="Succeeded" />;
    case "failed":
      return <XCircle className={cn(cls, "text-destructive")} aria-label="Failed" />;
    case "running":
      return <Loader2 className={cn(cls, "animate-spin text-primary")} aria-label="Running" />;
    default:
      return <CircleDashed className={cn(cls, "text-muted-foreground")} aria-label="Queued" />;
  }
}

/** One job with its stage and progress (polled by the caller). */
export function JobRow({ job, compact }: { job: Job; compact?: boolean }) {
  const active = job.status === "queued" || job.status === "running";
  return (
    <div className="space-y-1.5">
      <div className="flex items-center gap-2 text-sm">
        <JobStatusIcon status={job.status} />
        <span className="font-medium">{humanize(job.kind)}</span>
        <span className="truncate text-muted-foreground">· {active ? stageLabel(job.stage) : job.status === "failed" ? "Failed" : "Done"}</span>
        <span className="ml-auto shrink-0 text-xs text-muted-foreground">{fmtRelative(job.finished_at ?? job.started_at ?? job.created_at)}</span>
      </div>
      {active && <Progress value={Math.round(job.progress * 100)} aria-label={`${humanize(job.kind)} progress`} />}
      {!compact && (job.error || job.message) && (
        <p className={cn("text-xs", job.error ? "text-destructive" : "text-muted-foreground")}>{job.error ?? job.message}</p>
      )}
    </div>
  );
}
