import { useQueryClient } from "@tanstack/react-query";
import { FileUp, Gauge, Loader2, Lock, LockOpen, Play, Tags } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { toast } from "sonner";

import { useApi } from "@/api/context";
import { errorMessage } from "@/api/errors";
import { isJobActive, qk, useCalibration, useJob } from "@/api/queries";
import type { EvalMetrics, EvalRun, LabelImportResult, Language } from "@/api/types";
import { ReliabilityDiagram } from "@/components/charts";
import { JobRow } from "@/components/JobProgress";
import { PageHeader } from "@/components/PageHeader";
import { EmptyState, ErrorState } from "@/components/states";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
import { Skeleton } from "@/components/ui/skeleton";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { fmtCount, fmtDateTime, fmtPercent, fmtRelative, fmtScore, humanize } from "@/lib/format";
import { LANGUAGE_META } from "@/lib/labels";

interface MetricDef {
  key: keyof EvalMetrics;
  label: string;
  fmt: (m: EvalMetrics) => string;
  sub?: (m: EvalMetrics) => string | null;
  target?: string;
  hint: string;
}

const METRICS: MetricDef[] = [
  {
    key: "precision_auto",
    label: "Auto-move precision",
    fmt: (m) => fmtPercent(m.precision_auto, 1),
    sub: (m) => (m.precision_auto_ci ? `95% CI ${fmtPercent(m.precision_auto_ci[0])}–${fmtPercent(m.precision_auto_ci[1])}` : null),
    target: "≥ 98%",
    hint: "Correct automatic moves ÷ evaluated automatic moves.",
  },
  { key: "coverage", label: "Coverage", fmt: (m) => fmtPercent(m.coverage, 1), target: "≥ 75%", hint: "Share of eligible conversations that would auto-move." },
  { key: "ece", label: "Expected calibration error", fmt: (m) => fmtScore(m.ece, 3), target: "≤ 0.05", hint: "Average gap between predicted confidence and observed accuracy." },
  { key: "brier", label: "Brier score", fmt: (m) => fmtScore(m.brier, 3), hint: "Mean squared error of the probabilities (lower is better)." },
  { key: "top1", label: "Top-1 accuracy", fmt: (m) => fmtPercent(m.top1, 1), hint: "Best candidate is the labelled project." },
  { key: "top3", label: "Top-3 recall", fmt: (m) => fmtPercent(m.top3, 1), hint: "Labelled project is among the top 3 candidates." },
  { key: "top5", label: "Top-5 recall", fmt: (m) => fmtPercent(m.top5, 1), hint: "Labelled project is among the top 5 candidates." },
  { key: "abstention_rate", label: "Abstention rate", fmt: (m) => fmtPercent(m.abstention_rate, 1), hint: "Share left to review or unchanged." },
  { key: "false_positive_rate", label: "False-positive rate", fmt: (m) => fmtPercent(m.false_positive_rate, 1), hint: "Wrong moves among all predictions." },
];

function MetricsTable({ run }: { run: EvalRun }) {
  const m = run.metrics;
  const langs = Object.entries(m.by_language ?? {}) as Array<[Language, NonNullable<EvalMetrics["by_language"][Language]>]>;
  return (
    <div className="space-y-5">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Metric</TableHead>
            <TableHead className="text-right">Value</TableHead>
            <TableHead className="hidden text-right sm:table-cell">Target</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {METRICS.map((d) => (
            <TableRow key={d.key}>
              <TableCell>
                <p className="font-medium">{d.label}</p>
                <p className="text-xs text-muted-foreground">{d.hint}</p>
              </TableCell>
              <TableCell className="tabular whitespace-nowrap text-right">
                {d.fmt(m)}
                {d.sub?.(m) && <p className="text-xs text-muted-foreground">{d.sub(m)}</p>}
              </TableCell>
              <TableCell className="hidden whitespace-nowrap text-right text-muted-foreground sm:table-cell">{d.target ?? "—"}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {langs.length > 0 && (
        <div className="space-y-2">
          <p className="text-xs font-medium text-muted-foreground">By language</p>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Language</TableHead>
                <TableHead className="text-right">n</TableHead>
                <TableHead className="text-right">Precision</TableHead>
                <TableHead className="text-right">Coverage</TableHead>
                <TableHead className="text-right">ECE</TableHead>
                <TableHead className="text-right">Top-1</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {langs.map(([lang, v]) => (
                <TableRow key={lang}>
                  <TableCell>{LANGUAGE_META[lang]?.label ?? lang}</TableCell>
                  <TableCell className="tabular text-right">{fmtCount(v.n ?? null)}</TableCell>
                  <TableCell className="tabular text-right">{fmtPercent(v.precision_auto ?? null)}</TableCell>
                  <TableCell className="tabular text-right">{fmtPercent(v.coverage ?? null)}</TableCell>
                  <TableCell className="tabular text-right">{fmtScore(v.ece ?? null, 3)}</TableCell>
                  <TableCell className="tabular text-right">{fmtPercent(v.top1 ?? null)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
    </div>
  );
}

function LabelsImport() {
  const api = useApi();
  const qc = useQueryClient();
  const ref = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<LabelImportResult | null>(null);

  const upload = async (file: File | undefined) => {
    if (!file) return;
    setBusy(true);
    setResult(null);
    try {
      const r = await api.importLabels(file);
      setResult(r);
      toast.success(`Imported ${r.imported} label${r.imported === 1 ? "" : "s"}`);
      void qc.invalidateQueries({ queryKey: qk.calibration });
      void qc.invalidateQueries({ queryKey: qk.stats });
    } catch (e) {
      toast.error("Label import failed", { description: errorMessage(e) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-3">
      <p className="text-sm text-muted-foreground">
        Already have labels? Upload a JSONL file, one object per line:{" "}
        <code className="break-all rounded bg-muted px-1 py-0.5 font-mono text-xs">{'{"conversation_id": "…", "project_id": "g-p-…" | null, "group": "optional"}'}</code>. Use{" "}
        <code className="font-mono text-xs">null</code> for “no project”; related conversations should share a group so they are split together.
      </p>
      <input ref={ref} type="file" accept=".jsonl,.json,application/jsonl" className="sr-only" aria-label="Labels file" onChange={(e) => {
        void upload(e.target.files?.[0]);
        e.target.value = "";
      }} />
      <Button variant="outline" onClick={() => ref.current?.click()} disabled={busy}>
        {busy ? <Loader2 className="animate-spin" /> : <FileUp />} Import labels (JSONL)
      </Button>
      {result && (
        <div className="rounded-lg border p-3 text-sm" role="status">
          <p>
            {fmtCount(result.imported)} imported · {fmtCount(result.skipped)} skipped
          </p>
          {result.errors.length > 0 && (
            <ul className="mt-1 list-disc pl-5 text-xs text-destructive">
              {result.errors.slice(0, 10).map((e, i) => (
                <li key={i}>{typeof e === "string" ? e : JSON.stringify(e)}</li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

function HeldOutProgress({ heldOut, needed }: { heldOut: number | null; needed: number }) {
  return (
    <div className="space-y-1">
      <div className="flex justify-between gap-2 text-xs text-muted-foreground">
        <span>Held-out test labels (last run)</span>
        <span className="tabular">
          {fmtCount(heldOut)} / {fmtCount(needed)} needed
        </span>
      </div>
      <Progress value={heldOut === null ? 0 : Math.min(100, (heldOut / Math.max(1, needed)) * 100)} aria-label="Held-out labels progress" />
    </div>
  );
}

export default function CalibrationPage() {
  const api = useApi();
  const qc = useQueryClient();
  const cal = useCalibration();
  const [jobId, setJobId] = useState<string | null>(null);
  const job = useJob(jobId);
  const [starting, setStarting] = useState(false);

  const jobDone = job.data && !isJobActive(job.data);
  useEffect(() => {
    if (!jobDone) return;
    void qc.invalidateQueries({ queryKey: qk.calibration });
    void qc.invalidateQueries({ queryKey: qk.status });
    void qc.invalidateQueries({ queryKey: qk.stats });
  }, [jobDone, qc]);

  const run = async () => {
    setStarting(true);
    try {
      const { job_id } = await api.runCalibration("default");
      setJobId(job_id);
      toast.success("Evaluation started");
    } catch (e) {
      toast.error("Could not start the evaluation", { description: errorMessage(e) });
    } finally {
      setStarting(false);
    }
  };

  const running = Boolean(job.data && isJobActive(job.data));

  return (
    <div className="space-y-5">
      <PageHeader
        title="Calibration"
        description="Scores only become probabilities after a calibrator is validated on held-out human labels. Until this gate opens, nothing can move automatically."
        actions={
          <Button onClick={() => void run()} disabled={starting || running}>
            {starting || running ? <Loader2 className="animate-spin" /> : <Play />} Run evaluation
          </Button>
        }
      />
      {job.data && (
        <Card>
          <CardContent className="p-4">
            <JobRow job={job.data} />
          </CardContent>
        </Card>
      )}

      {cal.isPending ? (
        <div className="grid gap-4 lg:grid-cols-2">
          <Skeleton className="h-56 rounded-xl" />
          <Skeleton className="h-56 rounded-xl" />
        </div>
      ) : cal.isError ? (
        <ErrorState error={cal.error} onRetry={() => void cal.refetch()} />
      ) : (
        <>
          <div className="grid gap-4 lg:grid-cols-2">
            <Card>
              <CardHeader>
                <CardTitle className="flex items-center gap-2">
                  {cal.data.gate.open ? <LockOpen className="size-4 text-success" aria-hidden="true" /> : <Lock className="size-4 text-amber-600 dark:text-amber-400" aria-hidden="true" />}
                  Release gate
                  <Badge variant={cal.data.gate.open ? "success" : "warning"} className="ml-auto">
                    {cal.data.gate.open ? "Open" : "Closed"}
                  </Badge>
                </CardTitle>
                <CardDescription>
                  {cal.data.active_calibrator
                    ? `Active calibrator: ${humanize(cal.data.active_calibrator.method)}, trained on ${fmtCount(cal.data.active_calibrator.trained_on)} labels ${fmtRelative(cal.data.active_calibrator.created_at)}.`
                    : "No active calibrator: confidence shown everywhere is the raw, uncalibrated score."}
                </CardDescription>
              </CardHeader>
              <CardContent>
                {cal.data.gate.open ? (
                  <p className="text-sm text-muted-foreground">Held-out metrics meet every target. Auto-move can be eligible (other gates still apply).</p>
                ) : (
                  <ul className="list-disc space-y-1 pl-5 text-sm">
                    {cal.data.gate.reasons.map((r) => (
                      <li key={r}>{r}</li>
                    ))}
                  </ul>
                )}
              </CardContent>
            </Card>
            <Card>
              <CardHeader>
                <CardTitle className="flex items-center gap-2">
                  <Tags className="size-4" aria-hidden="true" /> Labels
                </CardTitle>
                <CardDescription>Human-confirmed answers used to train and test the calibrator.</CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                <div className="flex items-baseline gap-2">
                  <span className="tabular text-3xl font-semibold">{fmtCount(cal.data.labels.total)}</span>
                  <span className="text-sm text-muted-foreground">labels</span>
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {Object.entries(cal.data.labels.by_source).map(([src, n]) => (
                    <Badge key={src} variant="secondary">
                      {humanize(src)} {fmtCount(n)}
                    </Badge>
                  ))}
                </div>
                <HeldOutProgress heldOut={cal.data.last_run?.split?.test ?? null} needed={cal.data.labels.heldout_needed} />
                <Alert variant="info" className="py-2">
                  <Gauge />
                  <AlertDescription className="text-xs">
                    Every decision in the <Link to="/review" className="text-primary hover:underline">review queue</Link> except “skip” becomes a label. Existing project
                    membership is only weak supervision and does not count toward the gate.
                  </AlertDescription>
                </Alert>
              </CardContent>
            </Card>
          </div>

          {cal.data.last_run ? (
            <div className="grid gap-4 lg:grid-cols-2">
              <Card>
                <CardHeader>
                  <CardTitle>Reliability diagram</CardTitle>
                  <CardDescription>
                    Last run {fmtRelative(cal.data.last_run.created_at)} on “{cal.data.last_run.dataset}”
                    {cal.data.last_run.split &&
                      ` · ${cal.data.last_run.split.train} train / ${cal.data.last_run.split.calibration} calibration / ${cal.data.last_run.split.test} test`}
                    . Points on the diagonal are perfectly calibrated.
                  </CardDescription>
                </CardHeader>
                <CardContent>
                  {cal.data.last_run.reliability.some((b) => b.count > 0) ? (
                    <ReliabilityDiagram bins={cal.data.last_run.reliability} />
                  ) : (
                    <p className="text-sm text-muted-foreground">Not enough samples per bin to draw the diagram.</p>
                  )}
                </CardContent>
              </Card>
              <Card>
                <CardHeader>
                  <CardTitle className="flex items-center gap-2">
                    Metrics
                    <Badge variant={cal.data.last_run.gate_passed ? "success" : "warning"} className="ml-auto">
                      {cal.data.last_run.gate_passed ? "Gate passed" : "Gate not passed"}
                    </Badge>
                  </CardTitle>
                  <CardDescription>n = {fmtCount(cal.data.last_run.metrics.n)} evaluated conversations. Small samples mean wide intervals.</CardDescription>
                </CardHeader>
                <CardContent>
                  <MetricsTable run={cal.data.last_run} />
                </CardContent>
              </Card>
            </div>
          ) : (
            <EmptyState
              icon={<Gauge />}
              title="No evaluation yet"
              description="Review some conversations to create labels, then run an evaluation to measure precision, coverage and calibration."
            />
          )}

          <div className="grid gap-4 lg:grid-cols-2">
            <Card>
              <CardHeader>
                <CardTitle>Import labels</CardTitle>
              </CardHeader>
              <CardContent>
                <LabelsImport />
              </CardContent>
            </Card>
            <Card>
              <CardHeader>
                <CardTitle>Evaluation runs</CardTitle>
              </CardHeader>
              <CardContent>
                {cal.data.runs.length === 0 ? (
                  <p className="text-sm text-muted-foreground">No runs yet.</p>
                ) : (
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>When</TableHead>
                        <TableHead className="text-right">n</TableHead>
                        <TableHead className="text-right">ECE</TableHead>
                        <TableHead className="text-right">Precision</TableHead>
                        <TableHead>Gate</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {cal.data.runs.map((r) => (
                        <TableRow key={r.id}>
                          <TableCell className="whitespace-nowrap text-xs" title={fmtDateTime(r.created_at)}>
                            {fmtRelative(r.created_at)}
                          </TableCell>
                          <TableCell className="tabular text-right">{fmtCount(r.metrics.n)}</TableCell>
                          <TableCell className="tabular text-right">{fmtScore(r.metrics.ece, 3)}</TableCell>
                          <TableCell className="tabular text-right">{fmtPercent(r.metrics.precision_auto)}</TableCell>
                          <TableCell>
                            <Badge variant={r.gate_passed ? "success" : "muted"}>{r.gate_passed ? "passed" : "closed"}</Badge>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
              </CardContent>
            </Card>
          </div>
          {!cal.data.gate.open && (
            <Alert variant="warning">
              <Lock />
              <div>
                <AlertTitle>Why this matters</AlertTitle>
                <AlertDescription>
                  A cosine similarity of 0.9 or an LLM saying “90%” is not a 90% chance of being right. Only a calibrator validated on held-out labels can make that
                  claim, so the 90% auto-move threshold is enforced against calibrated confidence only.
                </AlertDescription>
              </div>
            </Alert>
          )}
        </>
      )}
    </div>
  );
}
