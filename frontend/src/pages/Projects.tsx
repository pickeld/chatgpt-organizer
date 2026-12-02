import { FolderKanban, FolderOpen, LayoutGrid, Rows3, Search, Upload } from "lucide-react";
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";

import { useProjects } from "@/api/queries";
import type { ProjectRow } from "@/api/types";
import { SharingBadge, UnnamedBadge } from "@/components/badges";
import { Chips } from "@/components/Chips";
import { ConfidenceBar } from "@/components/ConfidenceBar";
import { PageHeader } from "@/components/PageHeader";
import { CardGridSkeleton, EmptyState, ErrorState } from "@/components/states";
import { Text } from "@/components/Text";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tooltip } from "@/components/ui/tooltip";
import { fmtCount } from "@/lib/format";

function ProjectFlags({ p }: { p: ProjectRow }) {
  return (
    <>
      {!p.name_known && <UnnamedBadge />}
      {p.is_empty && (
        <Tooltip content="No conversations: not profiled and never renamed by guesswork.">
          <Badge variant="muted">Empty</Badge>
        </Tooltip>
      )}
      {p.is_ambiguous && (
        <Tooltip content="Conversations do not share a clear purpose; rename proposals need review.">
          <Badge variant="warning">Ambiguous</Badge>
        </Tooltip>
      )}
    </>
  );
}

function ProjectCard({ p }: { p: ProjectRow }) {
  return (
    <Link to={`/projects/${encodeURIComponent(p.id)}`} className="group block rounded-xl focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
      <Card className="flex h-full flex-col gap-3 p-4 transition-colors group-hover:border-primary/40 group-hover:bg-accent/30">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <Text value={p.current_name} as="h3" lines={1} className="font-semibold" />
            {p.suggested_name && p.suggested_name !== p.current_name && (
              <p className="truncate text-xs text-muted-foreground">
                Suggested: <Text value={p.suggested_name} />
              </p>
            )}
          </div>
          <span className="tabular shrink-0 rounded-md bg-muted px-1.5 py-0.5 text-xs font-medium" aria-label={`${p.conversation_count} conversations`}>
            {fmtCount(p.conversation_count)}
          </span>
        </div>
        <div className="flex flex-wrap gap-1.5">
          <SharingBadge status={p.sharing_status} />
          <ProjectFlags p={p} />
        </div>
        <Text value={p.purpose} as="p" lines={2} fallback="No profile yet." className="text-sm text-muted-foreground" />
        <Chips items={p.primary_topics} max={4} />
        <div className="mt-auto space-y-1 pt-1">
          <p className="text-[11px] text-muted-foreground">Profile confidence · v{p.profile_version}</p>
          <ConfidenceBar value={p.profile_confidence} basis="raw" />
        </div>
      </Card>
    </Link>
  );
}

export default function ProjectsPage() {
  const projects = useProjects();
  const [q, setQ] = useState("");
  const [view, setView] = useState<"grid" | "table">("grid");

  const rows = useMemo(() => {
    const needle = q.trim().toLowerCase();
    const list = projects.data ?? [];
    const filtered = needle
      ? list.filter((p) => [p.current_name, p.purpose ?? "", ...p.primary_topics, ...p.aliases].join(" ").toLowerCase().includes(needle))
      : list;
    return [...filtered].sort((a, b) => b.conversation_count - a.conversation_count);
  }, [projects.data, q]);

  return (
    <div className="space-y-5">
      <PageHeader title="Projects" description="What each project is about, inferred from its conversations. Unknown names stay unknown until you provide them." />
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative min-w-[200px] flex-1 sm:max-w-xs">
          <Search className="pointer-events-none absolute left-2.5 top-2.5 size-4 text-muted-foreground" aria-hidden="true" />
          <Input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Filter projects…" className="pl-8" dir="auto" aria-label="Filter projects" />
        </div>
        <div className="ml-auto flex rounded-md border p-0.5" role="group" aria-label="View">
          <Button variant={view === "grid" ? "secondary" : "ghost"} size="icon-sm" aria-label="Grid view" aria-pressed={view === "grid"} onClick={() => setView("grid")}>
            <LayoutGrid />
          </Button>
          <Button variant={view === "table" ? "secondary" : "ghost"} size="icon-sm" aria-label="Table view" aria-pressed={view === "table"} onClick={() => setView("table")}>
            <Rows3 />
          </Button>
        </div>
      </div>

      {projects.isPending ? (
        <CardGridSkeleton />
      ) : projects.isError ? (
        <ErrorState error={projects.error} onRetry={() => void projects.refetch()} />
      ) : projects.data.length === 0 ? (
        <EmptyState
          icon={<FolderKanban />}
          title="No projects yet"
          description="Projects come from your ChatGPT export. Import it to see them here."
          action={
            <Button asChild>
              <Link to="/import">
                <Upload /> Import your export
              </Link>
            </Button>
          }
        />
      ) : rows.length === 0 ? (
        <EmptyState icon={<FolderOpen />} title="No project matches" description="Try a different word, in Hebrew or English." />
      ) : view === "grid" ? (
        <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
          {rows.map((p) => (
            <ProjectCard key={p.id} p={p} />
          ))}
        </div>
      ) : (
        <Card>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Project</TableHead>
                <TableHead className="text-right">Conversations</TableHead>
                <TableHead>Purpose</TableHead>
                <TableHead>Sharing</TableHead>
                <TableHead className="w-40">Profile</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((p) => (
                <TableRow key={p.id}>
                  <TableCell className="max-w-[260px]">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <Link to={`/projects/${encodeURIComponent(p.id)}`} className="min-w-0 font-medium hover:underline">
                        <Text value={p.current_name} lines={1} />
                      </Link>
                      <ProjectFlags p={p} />
                    </div>
                  </TableCell>
                  <TableCell className="tabular text-right">{fmtCount(p.conversation_count)}</TableCell>
                  <TableCell className="max-w-[360px]">
                    <Text value={p.purpose} as="p" lines={2} className="text-sm text-muted-foreground" />
                  </TableCell>
                  <TableCell>
                    <SharingBadge status={p.sharing_status} />
                  </TableCell>
                  <TableCell>
                    <ConfidenceBar value={p.profile_confidence} />
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Card>
      )}
    </div>
  );
}
