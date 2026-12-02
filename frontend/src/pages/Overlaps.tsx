import { GitCompareArrows } from "lucide-react";
import { Link } from "react-router-dom";

import { useOverlaps } from "@/api/queries";
import { PageHeader } from "@/components/PageHeader";
import { CardGridSkeleton, EmptyState, ErrorState } from "@/components/states";
import { Text } from "@/components/Text";
import { Badge, type BadgeProps } from "@/components/ui/badge";
import { Card, CardContent } from "@/components/ui/card";
import { Tooltip } from "@/components/ui/tooltip";
import { fmtPercent, humanize } from "@/lib/format";

const RELATION: Record<string, { variant: NonNullable<BadgeProps["variant"]>; hint: string }> = {
  duplicate: { variant: "destructive", hint: "Likely the same scope twice. Never merged automatically." },
  parent_child: { variant: "info", hint: "One looks like a sub-theme of the other." },
  overlapping: { variant: "warning", hint: "Shared topics; boundaries should be clarified." },
  distinct: { variant: "muted", hint: "Similar vocabulary but different purposes." },
};

export default function OverlapsPage() {
  const overlaps = useOverlaps();
  const rows = [...(overlaps.data ?? [])].sort((a, b) => b.similarity - a.similarity);
  return (
    <div className="space-y-5">
      <PageHeader
        title="Overlapping projects"
        description="Pairs of projects whose profiles look alike. The organizer suggests boundaries; it never merges or deletes projects."
      />
      {overlaps.isPending ? (
        <CardGridSkeleton count={2} className="xl:grid-cols-2" />
      ) : overlaps.isError ? (
        <ErrorState error={overlaps.error} onRetry={() => void overlaps.refetch()} />
      ) : rows.length === 0 ? (
        <EmptyState icon={<GitCompareArrows />} title="No overlaps found" description="Every project has a distinct profile. Overlaps are re-checked after each pipeline run." />
      ) : (
        <div className="grid gap-4 xl:grid-cols-2">
          {rows.map((o) => {
            const rel = RELATION[o.relation] ?? { variant: "outline" as const, hint: "" };
            const shared = Array.isArray((o.evidence as { shared_topics?: unknown }).shared_topics)
              ? ((o.evidence as { shared_topics: unknown[] }).shared_topics.filter((x) => typeof x === "string") as string[])
              : [];
            return (
              <Card key={o.id ?? `${o.project_a}-${o.project_b}`}>
                <CardContent className="space-y-4 p-5">
                  <div className="flex flex-wrap items-center gap-2">
                    <Link to={`/projects/${encodeURIComponent(o.project_a)}`} className="min-w-0 font-semibold hover:underline">
                      <Text value={o.project_a_name} fallback={o.project_a} lines={1} />
                    </Link>
                    <GitCompareArrows className="size-4 shrink-0 text-muted-foreground" aria-label="and" />
                    <Link to={`/projects/${encodeURIComponent(o.project_b)}`} className="min-w-0 font-semibold hover:underline">
                      <Text value={o.project_b_name} fallback={o.project_b} lines={1} />
                    </Link>
                    <Tooltip content={rel.hint}>
                      <Badge variant={rel.variant} className="ml-auto">
                        {humanize(o.relation)}
                      </Badge>
                    </Tooltip>
                  </div>
                  <div className="flex items-center gap-3">
                    <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-muted" role="meter" aria-label={`Profile similarity ${fmtPercent(o.similarity)}`} aria-valuenow={Math.round(o.similarity * 100)} aria-valuemin={0} aria-valuemax={100}>
                      <div className="h-full rounded-full bg-[hsl(var(--chart-1))]" style={{ width: `${o.similarity * 100}%` }} />
                    </div>
                    <span className="tabular text-sm text-muted-foreground">{fmtPercent(o.similarity)} similar</span>
                  </div>
                  {o.suggestion && (
                    <div className="rounded-lg bg-muted/40 p-3">
                      <p className="mb-1 text-xs font-medium text-muted-foreground">Suggestion</p>
                      <Text value={o.suggestion} as="p" className="text-sm" />
                    </div>
                  )}
                  {shared.length > 0 && (
                    <p className="text-xs text-muted-foreground">
                      Shared topics:{" "}
                      {shared.map((t, i) => (
                        <span key={t}>
                          {i > 0 && ", "}
                          <Text value={t} />
                        </span>
                      ))}
                    </p>
                  )}
                </CardContent>
              </Card>
            );
          })}
        </div>
      )}
    </div>
  );
}
