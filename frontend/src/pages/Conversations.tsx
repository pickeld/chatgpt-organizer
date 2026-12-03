import { ArrowRight, FilterX, MessagesSquare, Search, Upload } from "lucide-react";
import { useEffect, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";

import { useConversations, useProjects } from "@/api/queries";
import { type ConversationQuery, type ConversationSort, DECISIONS, type Decision, LANGUAGES, type Language } from "@/api/types";
import { DecisionBadge, LanguageBadge, ProvisionalBadge } from "@/components/badges";
import { ConfidenceBar } from "@/components/ConfidenceBar";
import { PageHeader } from "@/components/PageHeader";
import { Pagination } from "@/components/Pagination";
import { ProjectName } from "@/components/ProjectName";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/states";
import { Text } from "@/components/Text";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { useDebounced } from "@/hooks/useDebounced";
import { fmtDate, fmtRelative } from "@/lib/format";
import { DECISION_META, LANGUAGE_META } from "@/lib/labels";

const PAGE = 25;
const ALL = "__all__";
const SORTS: Record<ConversationSort, string> = { updated_desc: "Recently updated", confidence_desc: "Highest confidence", title: "Title" };

export default function ConversationsPage() {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const projects = useProjects();
  const [text, setText] = useState(params.get("q") ?? "");
  const debounced = useDebounced(text, 300);

  const set = (key: string, value: string | null) => {
    const next = new URLSearchParams(params);
    if (value === null || value === "" || value === ALL) next.delete(key);
    else next.set(key, value);
    if (key !== "offset") next.delete("offset");
    setParams(next, { replace: true });
  };

  useEffect(() => {
    if ((params.get("q") ?? "") !== debounced) set("q", debounced || null);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- only react to the debounced text
  }, [debounced]);

  const decision = params.get("decision");
  const language = params.get("language");
  const query: ConversationQuery = {
    q: params.get("q") ?? undefined,
    project_id: params.get("project_id") ?? undefined,
    decision: decision && (DECISIONS as readonly string[]).includes(decision) ? (decision as Decision) : undefined,
    language: language && (LANGUAGES as readonly string[]).includes(language) ? (language as Language) : undefined,
    sort: (params.get("sort") as ConversationSort | null) ?? "updated_desc",
    limit: PAGE,
    offset: Number(params.get("offset") ?? 0) || 0,
  };
  const list = useConversations(query);
  const filtered = Boolean(query.q || query.project_id || query.decision || query.language);

  return (
    <div className="space-y-5">
      <PageHeader title="Conversations" description="Every imported conversation with its current project and the classifier's latest decision." />

      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-[minmax(200px,1fr)_200px_170px_140px_170px_auto]">
        <div className="relative sm:col-span-2 lg:col-span-1">
          <Search className="pointer-events-none absolute left-2.5 top-2.5 size-4 text-muted-foreground" aria-hidden="true" />
          <Input value={text} onChange={(e) => setText(e.target.value)} placeholder="Search titles and summaries…" className="pl-8" dir="auto" aria-label="Search conversations" />
        </div>
        <Select value={query.project_id ?? ALL} onValueChange={(v) => set("project_id", v)}>
          <SelectTrigger aria-label="Project filter">
            <SelectValue placeholder="All projects" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>All projects</SelectItem>
            <SelectItem value="none">Unassigned</SelectItem>
            {(projects.data ?? []).map((p) => (
              <SelectItem key={p.id} value={p.id}>
                <bdi dir="auto">{p.current_name}</bdi>
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select value={query.decision ?? ALL} onValueChange={(v) => set("decision", v)}>
          <SelectTrigger aria-label="Decision filter">
            <SelectValue placeholder="All decisions" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>All decisions</SelectItem>
            {DECISIONS.map((d) => (
              <SelectItem key={d} value={d}>
                {DECISION_META[d].label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select value={query.language ?? ALL} onValueChange={(v) => set("language", v)}>
          <SelectTrigger aria-label="Language filter">
            <SelectValue placeholder="All languages" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>All languages</SelectItem>
            {LANGUAGES.map((l) => (
              <SelectItem key={l} value={l}>
                {LANGUAGE_META[l].label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select value={query.sort} onValueChange={(v) => set("sort", v === "updated_desc" ? null : v)}>
          <SelectTrigger aria-label="Sort">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {Object.entries(SORTS).map(([k, v]) => (
              <SelectItem key={k} value={k}>
                {v}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {filtered && (
          <Button
            variant="ghost"
            onClick={() => {
              setText("");
              setParams(new URLSearchParams(), { replace: true });
            }}
          >
            <FilterX /> Clear
          </Button>
        )}
      </div>

      <Card className="overflow-hidden">
        {list.isPending ? (
          <TableSkeleton rows={8} cols={5} />
        ) : list.isError ? (
          <ErrorState error={list.error} onRetry={() => void list.refetch()} className="m-4" />
        ) : list.data.total === 0 ? (
          filtered ? (
            <EmptyState icon={<FilterX />} title="No conversations match these filters" description="Clear a filter or search for something else." className="m-4 border-0" />
          ) : (
            <EmptyState
              icon={<MessagesSquare />}
              title="No conversations yet"
              description="Import your ChatGPT export to see conversations here."
              className="m-4 border-0"
              action={
                <Button asChild>
                  <Link to="/import">
                    <Upload /> Import
                  </Link>
                </Button>
              }
            />
          )
        ) : (
          <Table aria-busy={list.isFetching}>
            <TableHeader>
              <TableRow>
                <TableHead>Conversation</TableHead>
                <TableHead className="hidden md:table-cell">Current project</TableHead>
                <TableHead className="hidden lg:table-cell">Suggested</TableHead>
                <TableHead>Decision</TableHead>
                <TableHead className="hidden w-36 sm:table-cell">Confidence</TableHead>
                <TableHead className="hidden xl:table-cell">Updated</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {list.data.items.map((c) => (
                <TableRow
                  key={c.id}
                  className="cursor-pointer"
                  onClick={(e) => {
                    if ((e.target as HTMLElement).closest("a,button")) return;
                    navigate(`/conversations/${encodeURIComponent(c.id)}`);
                  }}
                >
                  <TableCell className="max-w-[320px]">
                    <div className="flex items-center gap-2">
                      <LanguageBadge language={c.language} />
                      <Link to={`/conversations/${encodeURIComponent(c.id)}`} className="min-w-0 font-medium hover:underline">
                        <Text value={c.title} fallback="Untitled" lines={1} />
                      </Link>
                    </div>
                    <p className="mt-0.5 text-xs text-muted-foreground md:hidden">
                      <ProjectName id={c.current_project_id} name={c.current_project_name} link={false} />
                    </p>
                  </TableCell>
                  <TableCell className="hidden max-w-[200px] md:table-cell">
                    <ProjectName id={c.current_project_id} name={c.current_project_name} />
                  </TableCell>
                  <TableCell className="hidden max-w-[200px] lg:table-cell">
                    {c.target_project_id && c.target_project_id !== c.current_project_id ? (
                      <span className="flex items-center gap-1.5">
                        <ArrowRight className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                        <ProjectName id={c.target_project_id} name={c.target_project_name} />
                      </span>
                    ) : (
                      <span className="text-muted-foreground">—</span>
                    )}
                  </TableCell>
                  <TableCell>
                    <span className="flex flex-wrap items-center gap-1">
                      <ProvisionalBadge provisional={c.provisional} />
                      <DecisionBadge decision={c.decision} />
                    </span>
                  </TableCell>
                  <TableCell className="hidden sm:table-cell">
                    <ConfidenceBar value={c.confidence ?? c.raw_score} basis={c.confidence !== null ? "calibrated" : "raw"} />
                  </TableCell>
                  <TableCell className="hidden whitespace-nowrap text-xs text-muted-foreground xl:table-cell" title={fmtDate(c.updated_at)}>
                    {fmtRelative(c.updated_at)}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </Card>
      {list.data && list.data.total > 0 && (
        <Pagination total={list.data.total} limit={PAGE} offset={query.offset ?? 0} onOffset={(o) => set("offset", o ? String(o) : null)} />
      )}
    </div>
  );
}
