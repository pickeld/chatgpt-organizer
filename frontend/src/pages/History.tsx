import { useQueryClient } from "@tanstack/react-query";
import { History as HistoryIcon, Loader2, RotateCcw, ScrollText, Search } from "lucide-react";
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { toast } from "sonner";

import { useApi } from "@/api/context";
import { errorMessage, isApiError } from "@/api/errors";
import { useAudit, useOperations, useProjects } from "@/api/queries";
import type { Operation } from "@/api/types";
import { PageHeader } from "@/components/PageHeader";
import { Pagination } from "@/components/Pagination";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/states";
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
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Tooltip } from "@/components/ui/tooltip";
import { useDebounced } from "@/hooks/useDebounced";
import { fmtDateTime, fmtRelative, humanize, shortId } from "@/lib/format";

const PAGE = 25;

/** Operation status for display: "succeeded" only counts once the postcondition was verified. */
function opStatus(op: Operation): { label: string; variant: NonNullable<BadgeProps["variant"]>; hint: string } {
  switch (op.status) {
    case "succeeded":
      return op.verified_at
        ? { label: "Verified", variant: "success", hint: `Postcondition verified ${fmtDateTime(op.verified_at)}` }
        : { label: "Unverified", variant: "warning", hint: "Executed, but the postcondition has not been verified yet." };
    case "failed":
      return { label: "Failed", variant: "destructive", hint: op.error ?? "" };
    case "unknown":
      return { label: "Unknown outcome", variant: "warning", hint: "Reconciled against fresh state before any retry." };
    case "rolled_back":
      return { label: "Rolled back", variant: "muted", hint: "" };
    default:
      return { label: humanize(op.status), variant: "secondary", hint: "" };
  }
}

type NameLookup = (projectId: string) => string | undefined;

/** Human-readable previous/new state of an operation; project ids are shown by name when known. */
function describeState(v: unknown, nameOf: NameLookup = () => undefined): string {
  if (v === null || v === undefined) return "—";
  if (typeof v === "object") {
    const o = v as Record<string, unknown>;
    if ("project_id" in o) return o.project_id ? (nameOf(String(o.project_id)) ?? String(o.project_id)) : "no project";
    if ("name" in o) return String(o.name);
    return JSON.stringify(v);
  }
  return String(v);
}

function RollbackButton({ op, nameOf }: { op: Operation; nameOf: NameLookup }) {
  const api = useApi();
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [conflict, setConflict] = useState<{ detail: string; reasons: string[] } | null>(null);
  const unavailable =
    op.status === "rolled_back" || op.rollback_status === "rolled_back"
      ? "Already rolled back"
      : op.rollback_status === "unsupported"
        ? "The adapter cannot undo this operation"
        : op.status !== "succeeded"
          ? "Only completed operations can be rolled back"
          : null;

  const run = async () => {
    setBusy(true);
    setConflict(null);
    try {
      await api.rollbackOperation(op.id);
      toast.success("Rollback recorded", { description: op.adapter === "manual" ? "Manual adapter: restore the previous state in ChatGPT; the next import verifies it." : undefined });
      setOpen(false);
      void qc.invalidateQueries({ queryKey: ["operations"] });
      void qc.invalidateQueries({ queryKey: ["audit"] });
    } catch (e) {
      if (isApiError(e) && e.status === 409) setConflict({ detail: e.detail, reasons: e.reasons });
      else {
        toast.error("Rollback failed", { description: errorMessage(e) });
        setOpen(false);
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <Tooltip content={unavailable ?? "Restore the previous state"}>
        <span tabIndex={unavailable ? 0 : undefined} className="inline-flex">
          <Button size="sm" variant="outline" disabled={Boolean(unavailable)} onClick={() => setOpen(true)}>
            <RotateCcw /> Rollback
          </Button>
        </span>
      </Tooltip>
      <AlertDialog
        open={open}
        onOpenChange={(o) => {
          setOpen(o);
          if (!o) setConflict(null);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Roll back this operation?</AlertDialogTitle>
            <AlertDialogDescription>
              {humanize(op.operation_type)} of <span className="font-mono">{shortId(op.entity_id, 14)}</span>: restore{" "}
              <bdi className="font-medium text-foreground">{describeState(op.previous_state, nameOf)}</bdi>. It is refused if a later change would be overwritten.
            </AlertDialogDescription>
          </AlertDialogHeader>
          {conflict && (
            <div role="alert" className="rounded-lg border border-destructive/40 bg-destructive/5 p-3 text-sm">
              <p className="font-medium text-destructive">{conflict.detail}</p>
              {conflict.reasons.length > 0 && (
                <ul className="mt-1 list-disc pl-5 text-muted-foreground">
                  {conflict.reasons.map((r) => (
                    <li key={r}>{r}</li>
                  ))}
                </ul>
              )}
            </div>
          )}
          <AlertDialogFooter>
            <AlertDialogCancel>{conflict ? "Close" : "Cancel"}</AlertDialogCancel>
            {!conflict && (
              <AlertDialogAction
                destructive
                disabled={busy}
                onClick={(e) => {
                  e.preventDefault();
                  void run();
                }}
              >
                {busy && <Loader2 className="animate-spin" />} Roll back
              </AlertDialogAction>
            )}
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}

function OperationsTab() {
  const [offset, setOffset] = useState(0);
  const ops = useOperations(PAGE, offset);
  const projects = useProjects();
  const nameOf: NameLookup = (id) => projects.data?.find((p) => p.id === id)?.current_name;
  if (ops.isPending) return <TableSkeleton rows={4} cols={5} />;
  if (ops.isError) return <ErrorState error={ops.error} onRetry={() => void ops.refetch()} className="m-4" />;
  if (ops.data.total === 0)
    return (
      <EmptyState
        icon={<HistoryIcon />}
        title="No operations yet"
        description="Operations are recorded when plan items are applied (manually or by an adapter) and verified by an import."
        className="m-4 border-0"
      />
    );
  return (
    <div className="space-y-3">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Operation</TableHead>
            <TableHead>Change</TableHead>
            <TableHead>Status</TableHead>
            <TableHead className="hidden md:table-cell">Adapter</TableHead>
            <TableHead className="hidden lg:table-cell">When</TableHead>
            <TableHead className="text-right">
              <span className="sr-only">Actions</span>
            </TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {ops.data.items.map((op) => {
            const st = opStatus(op);
            return (
              <TableRow key={op.id}>
                <TableCell>
                  <p className="font-medium">{humanize(op.operation_type)}</p>
                  <p className="font-mono text-xs text-muted-foreground" title={op.entity_id}>
                    {shortId(op.entity_id, 16)}
                  </p>
                </TableCell>
                <TableCell className="max-w-[260px] text-xs">
                  <bdi className="break-all">{describeState(op.previous_state, nameOf)}</bdi> → <bdi className="break-all font-medium">{describeState(op.new_state, nameOf)}</bdi>
                </TableCell>
                <TableCell>
                  <Tooltip content={st.hint}>
                    <Badge variant={st.variant}>{st.label}</Badge>
                  </Tooltip>
                  {op.rollback_status && op.rollback_status !== "possible" && (
                    <p className="mt-1 text-xs text-muted-foreground">rollback: {humanize(op.rollback_status)}</p>
                  )}
                  {op.error && <p className="mt-1 max-w-[240px] text-xs text-destructive">{op.error}</p>}
                </TableCell>
                <TableCell className="hidden font-mono text-xs md:table-cell">{op.adapter}</TableCell>
                <TableCell className="hidden whitespace-nowrap text-xs text-muted-foreground lg:table-cell" title={fmtDateTime(op.executed_at ?? op.created_at)}>
                  {fmtRelative(op.executed_at ?? op.created_at)}
                </TableCell>
                <TableCell className="text-right">
                  <RollbackButton op={op} nameOf={nameOf} />
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
      <div className="px-3 pb-3">
        <Pagination total={ops.data.total} limit={PAGE} offset={offset} onOffset={setOffset} />
      </div>
    </div>
  );
}

function AuditTab() {
  const [params, setParams] = useSearchParams();
  const [text, setText] = useState(params.get("action") ?? "");
  const action = useDebounced(text.trim(), 300);
  const [offset, setOffset] = useState(0);
  const audit = useAudit({ limit: PAGE, offset, action: action || undefined });

  return (
    <div className="space-y-3 p-3">
      <div className="relative max-w-xs">
        <Search className="pointer-events-none absolute left-2.5 top-2.5 size-4 text-muted-foreground" aria-hidden="true" />
        <Input
          value={text}
          onChange={(e) => {
            setText(e.target.value);
            setOffset(0);
            const next = new URLSearchParams(params);
            if (e.target.value) next.set("action", e.target.value);
            else next.delete("action");
            setParams(next, { replace: true });
          }}
          placeholder="Filter by action (e.g. review)"
          className="pl-8"
          aria-label="Filter audit log by action"
        />
      </div>
      {audit.isPending ? (
        <TableSkeleton rows={6} cols={4} />
      ) : audit.isError ? (
        <ErrorState error={audit.error} onRetry={() => void audit.refetch()} />
      ) : audit.data.total === 0 ? (
        <EmptyState icon={<ScrollText />} title={action ? "No matching entries" : "The audit log is empty"} description="Every import, review, plan change and operation is recorded here." className="border-0" />
      ) : (
        <>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>When</TableHead>
                <TableHead>Actor</TableHead>
                <TableHead>Action</TableHead>
                <TableHead className="hidden md:table-cell">Entity</TableHead>
                <TableHead className="hidden lg:table-cell">Details</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {audit.data.items.map((a) => (
                <TableRow key={a.id}>
                  <TableCell className="whitespace-nowrap text-xs text-muted-foreground" title={fmtDateTime(a.ts)}>
                    {fmtRelative(a.ts)}
                  </TableCell>
                  <TableCell className="font-mono text-xs">{a.actor}</TableCell>
                  <TableCell>
                    <Badge variant="secondary" className="font-mono">
                      {a.action}
                    </Badge>
                  </TableCell>
                  <TableCell className="hidden text-xs md:table-cell">
                    {a.entity_type && <span className="text-muted-foreground">{a.entity_type} </span>}
                    {a.entity_id && (
                      <span className="font-mono" title={a.entity_id}>
                        {shortId(a.entity_id, 14)}
                      </span>
                    )}
                  </TableCell>
                  <TableCell className="hidden max-w-[360px] lg:table-cell">
                    {a.details && typeof a.details === "object" && Object.keys(a.details).length > 0 ? (
                      <code className="block truncate font-mono text-xs text-muted-foreground" title={JSON.stringify(a.details)} dir="auto">
                        {JSON.stringify(a.details)}
                      </code>
                    ) : (
                      <span className="text-xs text-muted-foreground">—</span>
                    )}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
          <Pagination total={audit.data.total} limit={PAGE} offset={offset} onOffset={setOffset} />
        </>
      )}
    </div>
  );
}

export default function HistoryPage() {
  const [params, setParams] = useSearchParams();
  const tab = params.get("tab") === "audit" ? "audit" : "operations";
  return (
    <div className="space-y-5">
      <PageHeader
        title="History"
        description="Operations with their verification and rollback state, and the full audit log. An operation only counts as done once a fresh read verified it."
      />
      <Tabs
        value={tab}
        onValueChange={(v) => {
          const next = new URLSearchParams(params);
          if (v === "audit") next.set("tab", "audit");
          else next.delete("tab");
          setParams(next, { replace: true });
        }}
      >
        <TabsList>
          <TabsTrigger value="operations">
            <HistoryIcon className="size-4" /> Operations
          </TabsTrigger>
          <TabsTrigger value="audit">
            <ScrollText className="size-4" /> Audit log
          </TabsTrigger>
        </TabsList>
        <TabsContent value="operations">
          <Card>
            <OperationsTab />
          </Card>
        </TabsContent>
        <TabsContent value="audit">
          <Card>
            <AuditTab />
          </Card>
        </TabsContent>
      </Tabs>
    </div>
  );
}
