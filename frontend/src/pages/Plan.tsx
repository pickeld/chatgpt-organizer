import { useQueryClient } from "@tanstack/react-query";
import {
  ArrowRight,
  CheckCircle2,
  CircleDashed,
  ClipboardCheck,
  Download,
  FileJson,
  FileSpreadsheet,
  FileText,
  Info,
  Loader2,
  Lock,
  PenLine,
  Play,
  RotateCcw,
  SkipForward,
  Wand2,
} from "lucide-react";
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { toast } from "sonner";

import { useApi } from "@/api/context";
import { errorMessage, isApiError } from "@/api/errors";
import { qk, useCreatePlan, usePlan, usePlans, useStatus } from "@/api/queries";
import type { PlanExportFormat, PlanItemRow, Status } from "@/api/types";
import { OpenInChatGPT } from "@/components/OpenInChatGPT";
import { PageHeader } from "@/components/PageHeader";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/states";
import { Text } from "@/components/Text";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge, type BadgeProps } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { Progress } from "@/components/ui/progress";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Tooltip } from "@/components/ui/tooltip";
import { fmtCount, fmtDateTime, fmtPercent, fmtRelative, humanize } from "@/lib/format";
import { applyBlockers } from "@/lib/gates";
import { downloadBlob } from "@/lib/utils";

const STATUS: Record<string, { label: string; variant: NonNullable<BadgeProps["variant"]>; hint: string }> = {
  pending: { label: "To do", variant: "outline", hint: "Apply it in ChatGPT, then mark it applied." },
  marked_applied: { label: "Marked applied", variant: "info", hint: "Waiting for the next import to confirm it." },
  verified: { label: "Verified", variant: "success", hint: "The latest import shows the expected result." },
  skipped: { label: "Skipped", variant: "muted", hint: "You chose not to apply this item." },
  failed: { label: "Failed", variant: "destructive", hint: "The next import did not show the expected result. Check it in ChatGPT." },
  stale: { label: "Stale", variant: "warning", hint: "The conversation or project changed since the plan was made. Regenerate the plan." },
  superseded: { label: "Superseded", variant: "muted", hint: "A newer plan replaced this item." },
};

function instruction(it: PlanItemRow) {
  if (it.kind === "rename") {
    return (
      <>
        Rename project <Text value={it.from_name ?? it.from_value} className="font-medium" /> to <Text value={it.to_name ?? it.to_value} className="font-semibold" />
      </>
    );
  }
  return (
    <>
      Move to <Text value={it.to_name ?? it.to_value} fallback="(no project)" className="font-semibold" />
      {it.from_value ? (
        <span className="text-muted-foreground">
          {" "}
          (from <Text value={it.from_name ?? it.from_value} />)
        </span>
      ) : (
        <span className="text-muted-foreground"> (currently unassigned)</span>
      )}
    </>
  );
}

function PlanItem({ planId, it }: { planId: string; it: PlanItemRow }) {
  const api = useApi();
  const qc = useQueryClient();
  const [busy, setBusy] = useState(false);
  const meta = STATUS[it.status] ?? { label: humanize(it.status), variant: "outline" as const, hint: "" };
  const mutable = it.status === "pending" || it.status === "marked_applied" || it.status === "skipped";

  const mark = async (status: "marked_applied" | "skipped" | "pending") => {
    setBusy(true);
    try {
      await api.markPlanItem(planId, it.id, status);
      void qc.invalidateQueries({ queryKey: qk.plan(planId) });
      void qc.invalidateQueries({ queryKey: qk.stats });
    } catch (e) {
      toast.error("Could not update the item", { description: errorMessage(e) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <li className="flex flex-col gap-3 py-3.5 sm:flex-row sm:items-center" data-status={it.status}>
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex items-center gap-2">
          {it.kind === "rename" ? (
            <PenLine className="size-4 shrink-0 text-muted-foreground" aria-label="Rename" />
          ) : it.status === "verified" ? (
            <CheckCircle2 className="size-4 shrink-0 text-success" aria-hidden="true" />
          ) : (
            <CircleDashed className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          )}
          <Text value={it.entity_title} fallback={it.entity_id} lines={1} className="min-w-0 font-medium" />
          <Tooltip content={meta.hint}>
            <Badge variant={meta.variant} className="shrink-0">
              {meta.label}
            </Badge>
          </Tooltip>
        </div>
        <p className="ps-6 text-sm">{instruction(it)}</p>
        <p className="ps-6 text-xs text-muted-foreground">
          {it.confidence !== null && <>score {fmtPercent(it.confidence)} · </>}
          <Text value={it.reason} />
          {it.marked_at && it.status === "marked_applied" && <> · marked {fmtRelative(it.marked_at)}</>}
          {it.verified_at && <> · verified {fmtRelative(it.verified_at)}</>}
        </p>
      </div>
      <div className="flex flex-wrap items-center gap-2 ps-6 sm:ps-0">
        <OpenInChatGPT href={it.deep_link} label={it.kind === "move" ? "Open conversation" : "Open project"} />
        {mutable &&
          (it.status === "pending" ? (
            <>
              <Button size="sm" variant="success" disabled={busy} onClick={() => void mark("marked_applied")}>
                {busy ? <Loader2 className="animate-spin" /> : <CheckCircle2 />} Mark applied
              </Button>
              <Button size="sm" variant="ghost" disabled={busy} onClick={() => void mark("skipped")} aria-label="Skip item">
                <SkipForward /> Skip
              </Button>
            </>
          ) : (
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => void mark("pending")}>
              <RotateCcw /> Undo
            </Button>
          ))}
      </div>
    </li>
  );
}

function ApplyButton({ planId, status }: { planId: string; status: Status | undefined }) {
  const api = useApi();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const blockers = applyBlockers(status);
  const disabled = blockers.length > 0;

  const apply = async () => {
    setBusy(true);
    try {
      await api.applyPlan(planId);
      toast.success("Apply started", { description: "Each operation is verified before it counts as done." });
    } catch (e) {
      if (isApiError(e) && e.status === 409) {
        toast.error(e.detail || "Plan cannot be applied", { description: e.reasons.join(" · ") || undefined });
      } else toast.error("Apply failed", { description: errorMessage(e) });
    } finally {
      setBusy(false);
      setOpen(false);
    }
  };

  return (
    <>
      <Tooltip content={disabled ? "Automatic apply is unavailable — see the reasons below." : "Apply eligible items through the write adapter"}>
        <span tabIndex={disabled ? 0 : undefined} className="inline-flex">
          <Button variant={status?.mode === "live" ? "destructive" : "outline"} disabled={disabled || busy} onClick={() => setOpen(true)} aria-describedby={disabled ? "apply-blockers" : undefined}>
            {disabled ? <Lock /> : <Play />} Apply automatically
          </Button>
        </span>
      </Tooltip>
      <AlertDialog open={open} onOpenChange={setOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Apply this plan to ChatGPT?</AlertDialogTitle>
            <AlertDialogDescription>
              Eligible items are applied through the write adapter, one at a time, each verified by a fresh read. This changes your ChatGPT account.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction destructive onClick={() => void apply()}>
              Apply
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}

export default function PlanPage() {
  const api = useApi();
  const plans = usePlans();
  const status = useStatus();
  const create = useCreatePlan();
  const [chosen, setChosen] = useState<string | null>(null);
  const planId = chosen ?? plans.data?.find((p) => p.status !== "superseded")?.id ?? plans.data?.[0]?.id ?? null;
  const plan = usePlan(planId);

  const items = useMemo(() => plan.data?.items ?? [], [plan.data]);
  const groups = useMemo(() => {
    const map = new Map<string, { title: string; items: PlanItemRow[] }>();
    for (const it of items) {
      const key = it.kind === "rename" ? "__rename" : `to:${it.to_value ?? "none"}`;
      const title = it.kind === "rename" ? "Project renames" : (it.to_name ?? it.to_value ?? "No project");
      if (!map.has(key)) map.set(key, { title, items: [] });
      map.get(key)?.items.push(it);
    }
    return [...map.entries()].sort(([a], [b]) => (a === "__rename" ? 1 : b === "__rename" ? -1 : 0));
  }, [items]);

  const counts = items.reduce<Record<string, number>>((acc, it) => ({ ...acc, [it.status]: (acc[it.status] ?? 0) + 1 }), {});
  const actionable = items.filter((it) => it.status !== "superseded").length;
  const handled = (counts.marked_applied ?? 0) + (counts.verified ?? 0) + (counts.skipped ?? 0);

  const exportAs = async (format: PlanExportFormat) => {
    if (!planId) return;
    try {
      const f = await api.exportPlan(planId, format);
      downloadBlob(f.blob, f.filename);
    } catch (e) {
      toast.error("Export failed", { description: errorMessage(e) });
    }
  };

  const generate = () =>
    create.mutate(undefined, {
      onSuccess: (r) => {
        setChosen(r.plan_id);
        toast.success("Plan generated", { description: "Built from the latest results, accepted reviews and approved renames." });
      },
      onError: (e) => toast.error("Could not generate a plan", { description: errorMessage(e) }),
    });

  const blockers = applyBlockers(status.data);
  const selected = plans.data?.find((p) => p.id === planId);

  return (
    <div className="space-y-5">
      <PageHeader
        title="Apply checklist"
        description="The organization plan as a manual checklist: open each conversation in ChatGPT, move it, and mark it applied."
        actions={
          <>
            <Button onClick={generate} disabled={create.isPending}>
              {create.isPending ? <Loader2 className="animate-spin" /> : <Wand2 />} Generate plan
            </Button>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button variant="outline" disabled={!planId}>
                  <Download /> Export
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                <DropdownMenuItem onSelect={() => void exportAs("md")}>
                  <FileText /> Markdown checklist
                </DropdownMenuItem>
                <DropdownMenuItem onSelect={() => void exportAs("csv")}>
                  <FileSpreadsheet /> CSV
                </DropdownMenuItem>
                <DropdownMenuItem onSelect={() => void exportAs("json")}>
                  <FileJson /> JSON manifest
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
            {planId && <ApplyButton planId={planId} status={status.data} />}
          </>
        }
      />

      <Alert variant={status.data?.mode === "live" ? "destructive" : "warning"}>
        <Info />
        <div>
          <AlertTitle>{status.data?.mode === "live" ? "Live mode" : "Dry run: you apply each step by hand"}</AlertTitle>
          <AlertDescription>
            Nothing here changes ChatGPT by itself. After you move a conversation in ChatGPT, mark it applied. Verification happens on the{" "}
            <strong>next import</strong>: an item becomes “Verified” only when the new export shows the expected project, and “Failed” if it does not.
          </AlertDescription>
        </div>
      </Alert>

      {blockers.length > 0 && (
        <div id="apply-blockers" className="rounded-lg border bg-muted/30 p-3 text-sm">
          <p className="mb-1 flex items-center gap-1.5 font-medium">
            <Lock className="size-3.5" aria-hidden="true" /> Automatic apply is disabled because:
          </p>
          <ul className="list-disc space-y-0.5 pl-5 text-muted-foreground">
            {blockers.map((b) => (
              <li key={b}>{b}</li>
            ))}
          </ul>
        </div>
      )}

      {plans.isPending ? (
        <Card>
          <TableSkeleton rows={5} cols={3} />
        </Card>
      ) : plans.isError ? (
        <ErrorState error={plans.error} onRetry={() => void plans.refetch()} />
      ) : !planId ? (
        <EmptyState
          icon={<ClipboardCheck />}
          title="No plan yet"
          description="Generate a plan from the latest classification results, your accepted reviews and approved renames."
          action={
            <Button onClick={generate} disabled={create.isPending}>
              <Wand2 /> Generate plan
            </Button>
          }
        />
      ) : (
        <>
          <Card>
            <CardContent className="flex flex-col gap-4 p-4 sm:flex-row sm:items-center">
              <div className="min-w-0 flex-1 space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
                  <span>
                    <span className="tabular font-semibold">{fmtCount(handled)}</span> of <span className="tabular">{fmtCount(actionable)}</span> handled
                  </span>
                  <span className="flex flex-wrap gap-1.5">
                    {Object.entries(counts).map(([s, n]) => (
                      <Badge key={s} variant={STATUS[s]?.variant ?? "outline"}>
                        {STATUS[s]?.label ?? humanize(s)} {n}
                      </Badge>
                    ))}
                  </span>
                </div>
                <Progress value={actionable ? (handled / actionable) * 100 : 0} aria-label="Checklist progress" />
              </div>
              {plans.data && plans.data.length > 1 && (
                <Select value={planId} onValueChange={setChosen}>
                  <SelectTrigger className="sm:w-64" aria-label="Plan">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {plans.data.map((p) => (
                      <SelectItem key={p.id} value={p.id}>
                        {fmtDateTime(p.created_at)} · {humanize(p.status)}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              )}
            </CardContent>
          </Card>

          {selected?.status === "superseded" && (
            <Alert variant="info">
              <Info />
              <AlertDescription>This plan was superseded by a newer one. Its items are shown for reference.</AlertDescription>
            </Alert>
          )}

          {plan.isPending ? (
            <Card>
              <TableSkeleton rows={5} cols={3} />
            </Card>
          ) : plan.isError ? (
            <ErrorState error={plan.error} onRetry={() => void plan.refetch()} />
          ) : items.length === 0 ? (
            <EmptyState
              icon={<CheckCircle2 />}
              title="Nothing to apply"
              description={
                <>
                  No eligible moves or approved renames. Work through the <Link to="/review" className="text-primary hover:underline">review queue</Link> or approve{" "}
                  <Link to="/names" className="text-primary hover:underline">renames</Link>, then generate a new plan.
                </>
              }
            />
          ) : (
            groups.map(([key, g]) => (
              <Card key={key}>
                <CardHeader className="flex-row items-center justify-between gap-2 space-y-0 pb-0">
                  <CardTitle className="flex min-w-0 items-center gap-2">
                    {key === "__rename" ? (
                      <PenLine className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                    ) : (
                      <ArrowRight className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                    )}
                    <Text value={g.title} lines={1} />
                  </CardTitle>
                  <span className="text-xs text-muted-foreground">{g.items.length} item{g.items.length === 1 ? "" : "s"}</span>
                </CardHeader>
                <CardContent>
                  <ul className="divide-y">
                    {g.items.map((it) => (
                      <PlanItem key={it.id} planId={planId} it={it} />
                    ))}
                  </ul>
                </CardContent>
              </Card>
            ))
          )}
        </>
      )}
    </div>
  );
}
