import { useQueryClient } from "@tanstack/react-query";
import { ArrowRight, Ban, Check, PenLine, X } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router-dom";
import { toast } from "sonner";

import { useApi } from "@/api/context";
import { errorMessage } from "@/api/errors";
import { qk, useNames } from "@/api/queries";
import type { NameRow } from "@/api/types";
import { ConfidenceBar } from "@/components/ConfidenceBar";
import { PageHeader } from "@/components/PageHeader";
import { CardGridSkeleton, EmptyState, ErrorState } from "@/components/states";
import { Text } from "@/components/Text";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge, type BadgeProps } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { fmtCount, humanize } from "@/lib/format";

const STATUS_VARIANT: Record<string, NonNullable<BadgeProps["variant"]>> = {
  keep: "muted",
  review: "warning",
  auto_eligible: "success",
  approved: "success",
  rejected: "muted",
  applied: "info",
};

function NameCard({ n }: { n: NameRow }) {
  const api = useApi();
  const qc = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [custom, setCustom] = useState(n.proposed_name ?? "");
  const [busy, setBusy] = useState(false);
  const decided = n.status === "approved" || n.status === "rejected" || n.status === "applied";

  const decide = async (action: "approve" | "reject", name?: string) => {
    setBusy(true);
    try {
      await api.decideName(n.project_id, action, name);
      toast.success(action === "approve" ? "Rename approved" : "Proposal rejected", {
        description: action === "approve" ? "It will be an item in the next plan. Nothing is renamed until you apply it in ChatGPT." : undefined,
      });
      setEditing(false);
      for (const key of [qk.names, qk.stats, qk.projects, qk.plans]) void qc.invalidateQueries({ queryKey: key });
    } catch (e) {
      toast.error("Could not save the decision", { description: errorMessage(e) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card>
      <CardContent className="space-y-4 p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Link to={`/projects/${encodeURIComponent(n.project_id)}`} className="text-xs text-muted-foreground hover:underline">
            {fmtCount(n.conversation_count)} conversations
          </Link>
          <Badge variant={STATUS_VARIANT[n.status] ?? "outline"}>{humanize(n.status)}</Badge>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-base">
          <Text value={n.current_name} className={n.proposed_name ? "text-muted-foreground" : "font-semibold"} />
          {n.proposed_name ? (
            <>
              <ArrowRight className="size-4 shrink-0 text-muted-foreground" aria-label="proposed name" />
              <Text value={n.proposed_name} className="font-semibold" />
            </>
          ) : (
            <Badge variant="muted">keep current name</Badge>
          )}
        </div>
        <ConfidenceBar value={n.calibrated_confidence ?? n.confidence} basis={n.calibrated_confidence !== null ? "calibrated" : "raw"} threshold={0.95} />
        {n.rationale && <Text value={n.rationale} as="p" className="text-sm text-muted-foreground" />}
        {n.evidence.length > 0 && (
          <div>
            <p className="mb-1 text-xs font-medium text-muted-foreground">Evidence</p>
            <ul className="space-y-0.5 text-sm">
              {n.evidence.map((e) => (
                <li key={e} className="flex gap-2">
                  <span className="text-muted-foreground" aria-hidden="true">
                    ·
                  </span>
                  <Text value={e} />
                </li>
              ))}
            </ul>
          </div>
        )}
        {n.blocked_reasons.length > 0 && (
          <Alert variant="warning" className="py-2">
            <Ban />
            <div>
              <AlertTitle className="text-xs">Not eligible for automatic rename</AlertTitle>
              <AlertDescription className="text-xs">
                <ul className="list-disc pl-4">
                  {n.blocked_reasons.map((r) => (
                    <li key={r}>{r}</li>
                  ))}
                </ul>
              </AlertDescription>
            </div>
          </Alert>
        )}
        {editing && (
          <div className="flex gap-2">
            <Input dir="auto" value={custom} onChange={(e) => setCustom(e.target.value)} aria-label="Name to approve" autoFocus />
            <Button disabled={!custom.trim() || busy} onClick={() => void decide("approve", custom.trim())}>
              Approve
            </Button>
          </div>
        )}
        {n.proposed_name && !decided && (
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="success" disabled={busy} onClick={() => void decide("approve")}>
              <Check /> Approve
            </Button>
            <Button size="sm" variant="outline" disabled={busy} onClick={() => setEditing((e) => !e)}>
              <PenLine /> Edit & approve
            </Button>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => void decide("reject")}>
              <X /> Reject
            </Button>
          </div>
        )}
        {n.status === "approved" && <p className="text-xs text-muted-foreground">Approved: it appears in the next generated plan as a manual step.</p>}
      </CardContent>
    </Card>
  );
}

export default function NamesPage() {
  const names = useNames();
  const order = ["review", "auto_eligible", "approved", "keep", "rejected", "applied"];
  const rows = [...(names.data ?? [])].sort((a, b) => order.indexOf(a.status) - order.indexOf(b.status));
  return (
    <div className="space-y-5">
      <PageHeader
        title="Renames"
        description="Better names proposed from what each project actually contains. Approving adds a rename to the next plan; nothing is ever renamed silently, and shared projects need explicit approval."
      />
      {names.isPending ? (
        <CardGridSkeleton count={4} className="xl:grid-cols-2" />
      ) : names.isError ? (
        <ErrorState error={names.error} onRetry={() => void names.refetch()} />
      ) : rows.length === 0 ? (
        <EmptyState
          icon={<PenLine />}
          title="No rename proposals"
          description="Proposals appear after projects are profiled. Empty or ambiguous projects never get one."
        />
      ) : (
        <div className="grid gap-4 xl:grid-cols-2">
          {rows.map((n) => (
            <NameCard key={n.project_id} n={n} />
          ))}
        </div>
      )}
    </div>
  );
}
