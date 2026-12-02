import {
  AlertOctagon,
  ArrowRight,
  CircleSlash,
  FileUp,
  FolderKanban,
  GitCompareArrows,
  ListChecks,
  MessagesSquare,
  PenLine,
  Play,
  Sparkles,
  Wand2,
} from "lucide-react";
import { Link, useNavigate } from "react-router-dom";
import { toast } from "sonner";

import { errorMessage } from "@/api/errors";
import { useCreatePlan, useJobs, useRunPipeline, useStats, useStatus } from "@/api/queries";
import type { Stats } from "@/api/types";
import { ConfidenceHistogram, DecisionBars, LanguageSplit } from "@/components/charts";
import { JobRow } from "@/components/JobProgress";
import { PageHeader } from "@/components/PageHeader";
import { StatCard } from "@/components/StatCard";
import { EmptyState, ErrorState } from "@/components/states";
import { OfflineModeNotice, StatusPanel } from "@/components/StatusPanel";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { fmtCount, fmtPercent } from "@/lib/format";

function QuickActions() {
  const navigate = useNavigate();
  const pipeline = useRunPipeline();
  const plan = useCreatePlan();
  return (
    <div className="flex flex-wrap gap-2">
      <Button asChild variant="outline">
        <Link to="/import">
          <FileUp /> Import export
        </Link>
      </Button>
      <Button
        variant="outline"
        disabled={pipeline.isPending}
        onClick={() =>
          pipeline.mutate(undefined, {
            onSuccess: () => toast.success("Pipeline started", { description: "Analysis, profiles and classification run in the background." }),
            onError: (e) => toast.error("Could not start the pipeline", { description: errorMessage(e) }),
          })
        }
      >
        <Play /> Run pipeline
      </Button>
      <Button
        disabled={plan.isPending}
        onClick={() =>
          plan.mutate(undefined, {
            onSuccess: () => {
              toast.success("Plan generated");
              navigate("/plan");
            },
            onError: (e) => toast.error("Could not generate a plan", { description: errorMessage(e) }),
          })
        }
      >
        <Wand2 /> Generate plan
      </Button>
    </div>
  );
}

function StatGrid({ stats, loading }: { stats: Stats | undefined; loading: boolean }) {
  const s = stats;
  return (
    <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
      <StatCard
        label="Projects"
        value={s?.projects_total}
        icon={<FolderKanban />}
        to="/projects"
        loading={loading}
        hint={s ? `${fmtCount(s.projects_named)} named · ${fmtCount(s.projects_unnamed)} unnamed · ${fmtCount(s.projects_empty)} empty` : undefined}
      />
      <StatCard
        label="Conversations"
        value={s?.conversations_total}
        icon={<MessagesSquare />}
        to="/conversations"
        loading={loading}
        hint={s ? `${fmtCount(s.assigned)} assigned · ${fmtCount(s.unassigned)} unassigned` : undefined}
      />
      <StatCard
        label="Review queue"
        value={s?.review_open}
        icon={<ListChecks />}
        to="/review"
        tone={s && s.review_open > 0 ? "warning" : "default"}
        loading={loading}
        hint="Needs a human decision"
      />
      <StatCard
        label="Auto-move eligible"
        value={s?.decisions.AUTO_MOVE ?? (s ? 0 : null)}
        icon={<Sparkles />}
        to="/conversations?decision=AUTO_MOVE"
        tone="success"
        loading={loading}
        hint="Every gate passed"
      />
      <StatCard
        label="No match"
        value={s?.decisions.NO_MATCH ?? (s ? 0 : null)}
        icon={<CircleSlash />}
        to="/conversations?decision=NO_MATCH"
        loading={loading}
        hint="Left unchanged"
      />
      <StatCard label="Rename proposals" value={s?.rename_proposals} icon={<PenLine />} to="/names" loading={loading} hint="Never applied silently" />
      <StatCard label="Overlapping projects" value={s?.overlaps} icon={<GitCompareArrows />} to="/overlaps" loading={loading} hint="Pairs to clarify" />
      <StatCard
        label="Failed operations"
        value={s?.operations_failed}
        icon={<AlertOctagon />}
        to="/history"
        tone={s && s.operations_failed > 0 ? "destructive" : "default"}
        loading={loading}
        hint={s ? `${fmtCount(s.plan.verified)} verified · ${fmtCount(s.plan.marked_applied)} awaiting verification` : undefined}
      />
    </div>
  );
}

export default function OverviewPage() {
  const stats = useStats();
  const status = useStatus();
  const jobs = useJobs(5);
  const navigate = useNavigate();
  const s = stats.data;

  if (stats.isError) return <ErrorState error={stats.error} onRetry={() => void stats.refetch()} />;

  const empty = s && s.conversations_total === 0;

  return (
    <div className="space-y-6">
      <PageHeader title="Overview" description="Real counts from your imported history. Nothing here is illustrative." actions={<QuickActions />} />

      <OfflineModeNotice status={status.data} />

      {empty ? (
        <EmptyState
          icon={<FileUp />}
          title="Import your ChatGPT export"
          description="Request an export in ChatGPT (Settings → Data controls → Export data), download the zip from the email, and upload it here. Everything is processed on this server."
          action={
            <Button asChild>
              <Link to="/import">
                Start import <ArrowRight />
              </Link>
            </Button>
          }
        />
      ) : (
        <StatGrid stats={s} loading={stats.isPending} />
      )}

      <div className="grid gap-4 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader>
            <CardTitle>Confidence distribution</CardTitle>
            <CardDescription>How sure the classifier is about each conversation's best project.</CardDescription>
          </CardHeader>
          <CardContent>
            {s ? (
              <ConfidenceHistogram bins={s.confidence_histogram.bins} basis={s.confidence_histogram.basis} />
            ) : (
              <Skeleton className="h-[220px]" />
            )}
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Decisions</CardTitle>
            <CardDescription>
              {s ? `${fmtCount(s.classified)} classified · ${fmtCount(s.unclassified)} not yet` : "Latest result per conversation"}
            </CardDescription>
          </CardHeader>
          <CardContent>
            {s ? <DecisionBars decisions={s.decisions} onSelect={(d) => navigate(`/conversations?decision=${d}`)} /> : <Skeleton className="h-[220px]" />}
          </CardContent>
        </Card>
      </div>

      <div className="grid gap-4 lg:grid-cols-3">
        <Card>
          <CardHeader>
            <CardTitle>Languages</CardTitle>
            <CardDescription>Detected per conversation.</CardDescription>
          </CardHeader>
          <CardContent>{s ? <LanguageSplit languages={s.languages} /> : <Skeleton className="h-20" />}</CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Evaluation</CardTitle>
            <CardDescription>Last held-out run.</CardDescription>
          </CardHeader>
          <CardContent className="space-y-2 text-sm">
            {s?.last_evaluation ? (
              <>
                <div className="grid grid-cols-2 gap-2">
                  <Metric label="Auto-move precision" value={fmtPercent(s.last_evaluation.metrics.precision_auto ?? null)} />
                  <Metric label="Coverage" value={fmtPercent(s.last_evaluation.metrics.coverage ?? null)} />
                  <Metric label="ECE" value={s.last_evaluation.metrics.ece?.toFixed(3) ?? "—"} />
                  <Metric label="Labels" value={fmtCount(s.labels)} />
                </div>
                <Link to="/calibration" className="inline-flex items-center gap-1 text-xs text-primary hover:underline">
                  Calibration details <ArrowRight className="size-3" />
                </Link>
              </>
            ) : s ? (
              <p className="text-muted-foreground">
                No evaluation yet. Review conversations to create labels ({fmtCount(s.labels)} so far), then run an evaluation on the{" "}
                <Link to="/calibration" className="text-primary hover:underline">
                  Calibration
                </Link>{" "}
                page.
              </p>
            ) : (
              <Skeleton className="h-20" />
            )}
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Recent jobs</CardTitle>
            <CardDescription>Imports, pipeline runs and evaluations.</CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            {jobs.isPending ? (
              <Skeleton className="h-20" />
            ) : jobs.data && jobs.data.length > 0 ? (
              jobs.data.map((j) => <JobRow key={j.id} job={j} compact />)
            ) : (
              <p className="text-sm text-muted-foreground">No jobs yet.</p>
            )}
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>System status</CardTitle>
          <CardDescription>What is enabled, and why gated features are off.</CardDescription>
        </CardHeader>
        <CardContent>{status.data ? <StatusPanel status={status.data} /> : status.isError ? <ErrorState error={status.error} /> : <Skeleton className="h-48" />}</CardContent>
      </Card>
    </div>
  );
}

function Metric({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-lg bg-muted/50 px-3 py-2">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="tabular font-semibold">{value}</p>
    </div>
  );
}
