import { useQueryClient } from "@tanstack/react-query";
import {
  ArrowRight,
  Check,
  ChevronLeft,
  ChevronRight,
  CircleSlash,
  Keyboard,
  ListChecks,
  PartyPopper,
  RefreshCw,
  SkipForward,
  Undo2,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { toast } from "sonner";

import { useApi } from "@/api/context";
import { errorMessage, isApiError } from "@/api/errors";
import { qk, useReviewQueue } from "@/api/queries";
import type { Candidate, ReviewItem, ReviewRequest } from "@/api/types";
import { NO_MATCH } from "@/api/types";
import { DecisionBadge, LanguageBadge, ProvisionalBadge, VerificationBadge } from "@/components/badges";
import { CandidatesList, Contradictions, EvidenceList } from "@/components/classification";
import { ConfidenceBar } from "@/components/ConfidenceBar";
import { PageHeader } from "@/components/PageHeader";
import { ProjectName } from "@/components/ProjectName";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/states";
import { Text } from "@/components/Text";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Progress } from "@/components/ui/progress";
import { useHotkeys } from "@/hooks/useHotkeys";
import { resultConfidence } from "@/lib/confidence";
import { cn } from "@/lib/utils";

const SHORTCUTS: Array<[keys: string[], action: string]> = [
  [["j", "↓"], "Next conversation"],
  [["k", "↑"], "Previous conversation"],
  [["Enter", "a"], "Accept the suggestion"],
  [["1", "–", "5"], "Choose candidate 1–5"],
  [["n"], "No match (leave unchanged)"],
  [["s"], "Skip (no label)"],
  [["u"], "Undo the last decision (while pending)"],
  [["?"], "Show these shortcuts"],
];

interface Pending {
  /** The item as shown when the decision was made; the queue may be refreshed while the decision waits for Undo. */
  item: ReviewItem;
  req: ReviewRequest;
  timer: ReturnType<typeof setTimeout> | null;
}

const SUGGESTION_CHANGED = "The suggestion changed while you were deciding. Check the new one before deciding again.";

/** The request as sent: it names the result the reviewer saw, so the server refuses (409) one replaced meanwhile. */
function submitted(p: Pending): ReviewRequest {
  const id = p.item.result.id;
  return id ? { ...p.req, result_id: id } : p.req;
}

function describe(req: ReviewRequest, item: ReviewItem): string {
  switch (req.action) {
    case "accept":
      return `Accepted: ${item.result.target_project_name ?? "suggestion"}`;
    case "choose": {
      const c = item.result.candidates.find((x) => x.project_id === req.project_id);
      return `Chose: ${c?.project_name ?? req.project_id}`;
    }
    case "no_match":
      return "Marked as no match";
    default:
      return "Skipped";
  }
}

/** Request for picking a candidate: the suggestion = accept, NO_MATCH = no_match, anything else = choose. */
function requestForCandidate(item: ReviewItem, c: Candidate): ReviewRequest {
  if (c.project_id === NO_MATCH) return { action: "no_match" };
  if (c.project_id === item.result.target_project_id) return { action: "accept" };
  return { action: "choose", project_id: c.project_id };
}

function ShortcutsDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (o: boolean) => void }) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>Keyboard shortcuts</DialogTitle>
          <DialogDescription>Triage without the mouse. Shortcuts are off while typing in a field.</DialogDescription>
        </DialogHeader>
        <dl className="divide-y text-sm">
          {SHORTCUTS.map(([keys, action]) => (
            <div key={action} className="flex items-center justify-between gap-4 py-2">
              <dt className="text-muted-foreground">{action}</dt>
              <dd className="flex gap-1">
                {keys.map((k) =>
                  k === "–" ? (
                    <span key={k} className="text-muted-foreground">
                      –
                    </span>
                  ) : (
                    <kbd key={k} className="min-w-6 rounded border bg-muted px-1.5 py-0.5 text-center font-mono text-xs">
                      {k}
                    </kbd>
                  ),
                )}
              </dd>
            </div>
          ))}
        </dl>
      </DialogContent>
    </Dialog>
  );
}

function QueueList({ items, selectedId, onSelect }: { items: ReviewItem[]; selectedId: string | null; onSelect: (id: string) => void }) {
  return (
    <ul className="divide-y" role="listbox" aria-label="Review queue">
      {items.map((it) => {
        const conf = resultConfidence(it.result);
        const selected = it.conversation.id === selectedId;
        return (
          <li key={it.conversation.id} role="option" aria-selected={selected}>
            <button
              type="button"
              onClick={() => onSelect(it.conversation.id)}
              className={cn(
                "w-full space-y-1.5 border-l-2 px-3 py-2.5 text-start transition-colors hover:bg-accent/50",
                selected ? "border-l-primary bg-accent/60" : "border-l-transparent",
              )}
            >
              <div className="flex items-center gap-2">
                <Text value={it.conversation.title} fallback="Untitled" lines={1} className="min-w-0 flex-1 text-sm font-medium" />
                <ProvisionalBadge provisional={it.result.provisional} />
                <LanguageBadge language={it.conversation.language} />
              </div>
              <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
                <ArrowRight className="size-3 shrink-0" aria-hidden="true" />
                <ProjectName id={it.result.target_project_id} name={it.result.target_project_name} link={false} emptyLabel="No match" />
              </div>
              <ConfidenceBar value={conf.value} basis={conf.basis} />
            </button>
          </li>
        );
      })}
    </ul>
  );
}

function ReviewDetail({
  item,
  onDecide,
  pendingChoice,
  changed = false,
}: {
  item: ReviewItem;
  onDecide: (req: ReviewRequest) => void;
  pendingChoice?: string | null;
  /** A decision on this conversation was refused because its suggestion was replaced. */
  changed?: boolean;
}) {
  const r = item.result;
  const conf = resultConfidence(r);
  return (
    <div className="space-y-5">
      {changed && (
        <Alert variant="warning" data-testid="review-changed">
          <RefreshCw />
          <AlertDescription>{SUGGESTION_CHANGED}</AlertDescription>
        </Alert>
      )}
      <div className="space-y-2">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <h2 className="min-w-0 text-lg font-semibold">
            <Link to={`/conversations/${encodeURIComponent(item.conversation.id)}`} className="hover:underline">
              <Text value={item.conversation.title} fallback="Untitled" />
            </Link>
          </h2>
          <div className="flex flex-wrap items-center gap-1.5">
            <ProvisionalBadge provisional={r.provisional} />
            <DecisionBadge decision={r.decision} />
            <VerificationBadge status={r.verification_status} />
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <ProjectName id={r.current_project_id} name={r.current_project_name} />
          <ArrowRight className="size-4 text-muted-foreground" aria-label="suggested" />
          <ProjectName id={r.target_project_id} name={r.target_project_name} className="font-semibold" emptyLabel="No match" />
          <ConfidenceBar value={conf.value} basis={conf.basis} className="ml-auto w-40" threshold={0.9} />
        </div>
      </div>

      {item.conversation.summary && (
        <div className="rounded-lg bg-muted/40 p-3">
          <p className="mb-1 text-xs font-medium text-muted-foreground">Summary</p>
          <Text value={item.conversation.summary} as="p" className="text-sm" />
        </div>
      )}

      {item.preview.length > 0 && (
        <div className="space-y-2">
          <p className="text-xs font-medium text-muted-foreground">What the user asked</p>
          <ul className="space-y-1.5">
            {item.preview.map((m) => (
              <li key={m.id} className="rounded-lg border-s-2 border-primary/40 bg-card px-3 py-2 text-sm">
                <Text value={m.text} as="p" lines={3} />
              </li>
            ))}
          </ul>
        </div>
      )}

      {r.decision_reasons.length > 0 && (
        <div>
          <p className="mb-1 text-xs font-medium text-muted-foreground">Why it needs review</p>
          <ul className="list-disc space-y-0.5 pl-5 text-sm text-muted-foreground">
            {r.decision_reasons.map((x) => (
              <li key={x}>{x}</li>
            ))}
          </ul>
        </div>
      )}

      <div className="space-y-2">
        <p className="text-xs font-medium text-muted-foreground">Candidates · press 1–{Math.min(5, r.candidates.length)} to choose</p>
        <CandidatesList result={r} showFeatures={false} selectedId={pendingChoice} onChoose={(c) => onDecide(requestForCandidate(item, c))} />
      </div>

      <div className="grid gap-4 md:grid-cols-2">
        <div className="space-y-2">
          <p className="text-xs font-medium text-muted-foreground">Evidence</p>
          <EvidenceList evidence={r.evidence} />
        </div>
        <div className="space-y-2">
          <p className="text-xs font-medium text-muted-foreground">Contradictions</p>
          <Contradictions items={r.contradictions} />
        </div>
      </div>
    </div>
  );
}

export default function ReviewPage({ undoWindowMs = 4000 }: { undoWindowMs?: number }) {
  const api = useApi();
  const qc = useQueryClient();
  const queue = useReviewQueue();
  const [decided, setDecided] = useState<Set<string>>(() => new Set());
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [pendingId, setPendingId] = useState<string | null>(null);
  const [savedCount, setSavedCount] = useState(0);
  const [helpOpen, setHelpOpen] = useState(false);
  /** Conversations whose decision was refused because the suggestion was replaced, until decided again. */
  const [changed, setChanged] = useState<Set<string>>(() => new Set());
  const pendingRef = useRef<Pending | null>(null);
  const detailRef = useRef<HTMLDivElement>(null);

  const items = useMemo(() => queue.data?.items ?? [], [queue.data]);
  const visible = useMemo(() => items.filter((i) => !decided.has(i.conversation.id)), [items, decided]);
  const current = visible.find((i) => i.conversation.id === selectedId) ?? visible[0] ?? null;
  const currentIdx = current ? visible.indexOf(current) : -1;
  const total = items.length;

  const commit = useCallback(
    (p: Pending) => {
      if (p.timer) clearTimeout(p.timer);
      if (pendingRef.current === p) {
        pendingRef.current = null;
        setPendingId(null);
      }
      const id = p.item.conversation.id;
      api
        .submitReview(id, submitted(p))
        .then(() => {
          setSavedCount((n) => n + 1);
          void qc.invalidateQueries({ queryKey: qk.stats });
          void qc.invalidateQueries({ queryKey: qk.calibration });
          void qc.invalidateQueries({ queryKey: qk.plans });
        })
        .catch((e: unknown) => {
          setDecided((d) => {
            const n = new Set(d);
            n.delete(id);
            return n;
          });
          if (isApiError(e) && e.status === 409) {
            // Nothing was saved: reload the queue so the item comes back with the suggestion that replaced it.
            setChanged((s) => new Set(s).add(id));
            void qc.invalidateQueries({ queryKey: qk.review });
            toast.warning("The suggestion changed", { description: SUGGESTION_CHANGED });
            return;
          }
          toast.error("Could not save the decision", { description: errorMessage(e) });
        });
    },
    [api, qc],
  );

  // Flush a pending decision when leaving the page or hiding the tab.
  useEffect(() => {
    const flush = () => {
      if (pendingRef.current) commit(pendingRef.current);
    };
    const onVisibility = () => {
      if (document.visibilityState === "hidden") flush();
    };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", flush);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("pagehide", flush);
      flush();
    };
  }, [commit]);

  useEffect(() => {
    detailRef.current?.scrollTo?.({ top: 0 });
  }, [current?.conversation.id]);

  const select = (idx: number) => {
    const it = visible[Math.max(0, Math.min(visible.length - 1, idx))];
    if (it) setSelectedId(it.conversation.id);
  };

  const undo = useCallback(() => {
    const p = pendingRef.current;
    if (!p) {
      toast.info("Nothing to undo", { description: "Decisions are saved a few seconds after you make them." });
      return;
    }
    if (p.timer) clearTimeout(p.timer);
    pendingRef.current = null;
    setPendingId(null);
    setDecided((d) => {
      const n = new Set(d);
      n.delete(p.item.conversation.id);
      return n;
    });
    setSelectedId(p.item.conversation.id);
    toast.dismiss(`review-${p.item.conversation.id}`);
  }, []);

  const decide = (req: ReviewRequest) => {
    if (!current) return;
    if (pendingRef.current) commit(pendingRef.current);
    const item = current;
    const next = visible[currentIdx + 1] ?? visible[currentIdx - 1] ?? null;
    setDecided((d) => new Set(d).add(item.conversation.id));
    setChanged((s) => {
      if (!s.has(item.conversation.id)) return s;
      const n = new Set(s);
      n.delete(item.conversation.id);
      return n;
    });
    setSelectedId(next?.conversation.id ?? null);
    const p: Pending = { item, req, timer: null };
    if (undoWindowMs <= 0) {
      commit(p);
      return;
    }
    p.timer = setTimeout(() => commit(p), undoWindowMs);
    pendingRef.current = p;
    setPendingId(item.conversation.id);
    toast(describe(req, item), {
      id: `review-${item.conversation.id}`,
      duration: undoWindowMs,
      action: { label: "Undo", onClick: undo },
    });
  };

  const accept = () => {
    if (!current) return;
    decide(current.result.target_project_id ? { action: "accept" } : { action: "no_match" });
  };
  const choose = (n: number) => {
    const c = current?.result.candidates[n - 1];
    if (current && c) decide(requestForCandidate(current, c));
  };

  useHotkeys({
    j: () => select(currentIdx + 1),
    ArrowDown: () => select(currentIdx + 1),
    k: () => select(currentIdx - 1),
    ArrowUp: () => select(currentIdx - 1),
    Enter: accept,
    a: accept,
    n: () => current && decide({ action: "no_match" }),
    s: () => current && decide({ action: "skip" }),
    u: undo,
    "1": () => choose(1),
    "2": () => choose(2),
    "3": () => choose(3),
    "4": () => choose(4),
    "5": () => choose(5),
    "?": () => setHelpOpen((o) => !o),
  });

  const done = total - visible.length;

  return (
    <div className="space-y-5">
      <PageHeader
        title="Review queue"
        description="Plausible moves that did not pass every gate. Your decisions (except skips) become calibration labels — the only way to open the release gate."
        actions={
          <>
            <Button variant="outline" size="sm" onClick={() => setHelpOpen(true)} aria-keyshortcuts="?">
              <Keyboard /> Shortcuts
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => {
                if (pendingRef.current) commit(pendingRef.current);
                setDecided(new Set());
                void queue.refetch();
              }}
              aria-label="Reload queue"
            >
              <RefreshCw />
            </Button>
          </>
        }
      />

      {total > 0 && (
        <div className="space-y-1.5">
          <div className="flex items-center justify-between text-xs text-muted-foreground">
            <span aria-live="polite" data-testid="review-progress">
              {done} of {total} reviewed · {visible.length} left
            </span>
            <span>{savedCount} saved this session</span>
          </div>
          <Progress value={total ? (done / total) * 100 : 0} aria-label="Review progress" />
        </div>
      )}

      {queue.isPending ? (
        <Card>
          <TableSkeleton rows={6} cols={2} />
        </Card>
      ) : queue.isError ? (
        <ErrorState error={queue.error} onRetry={() => void queue.refetch()} />
      ) : total === 0 ? (
        <EmptyState
          icon={<ListChecks />}
          title="Nothing to review"
          description="The queue fills after an import and pipeline run, with conversations whose best project is plausible but not certain."
          action={
            <Button asChild variant="outline">
              <Link to="/conversations">Browse conversations</Link>
            </Button>
          }
        />
      ) : !current ? (
        <EmptyState
          icon={<PartyPopper />}
          title="Queue cleared"
          description={
            <>
              Accepted moves are added to the next plan. Generate it on the <Link to="/plan" className="text-primary hover:underline">Apply checklist</Link> page.
            </>
          }
          action={
            pendingId ? (
              <Button variant="outline" onClick={undo}>
                <Undo2 /> Undo last
              </Button>
            ) : undefined
          }
        />
      ) : (
        <div className="grid gap-4 lg:grid-cols-[320px_minmax(0,1fr)]">
          <Card className="hidden max-h-[calc(100dvh-16rem)] overflow-y-auto scrollbar-thin lg:block">
            <QueueList items={visible} selectedId={current.conversation.id} onSelect={setSelectedId} />
          </Card>
          <Card className="flex min-w-0 flex-col">
            <div className="flex items-center gap-2 border-b px-4 py-2 text-xs text-muted-foreground">
              <span className="tabular">
                {currentIdx + 1} / {visible.length}
              </span>
              <div className="ml-auto flex gap-1">
                <Button variant="ghost" size="icon-sm" aria-label="Previous (k)" disabled={currentIdx <= 0} onClick={() => select(currentIdx - 1)}>
                  <ChevronLeft />
                </Button>
                <Button variant="ghost" size="icon-sm" aria-label="Next (j)" disabled={currentIdx >= visible.length - 1} onClick={() => select(currentIdx + 1)}>
                  <ChevronRight />
                </Button>
              </div>
            </div>
            <div ref={detailRef} className="flex-1 p-4 sm:p-5 lg:max-h-[calc(100dvh-20rem)] lg:overflow-y-auto lg:scrollbar-thin" data-testid="review-detail">
              <ReviewDetail item={current} onDecide={decide} changed={changed.has(current.conversation.id)} />
            </div>
            <div className="sticky bottom-0 z-10 flex gap-2 rounded-b-xl border-t bg-card p-3">
              <Button onClick={accept} className="flex-1 px-3 sm:flex-none sm:px-4" aria-keyshortcuts="Enter a">
                <Check /> Accept <kbd className="ml-1 hidden rounded bg-primary-foreground/20 px-1 font-mono text-[10px] sm:inline">A</kbd>
              </Button>
              <Button variant="outline" onClick={() => decide({ action: "no_match" })} className="flex-1 px-3 sm:flex-none sm:px-4" aria-keyshortcuts="n">
                <CircleSlash /> No match <kbd className="ml-1 hidden rounded bg-muted px-1 font-mono text-[10px] sm:inline">N</kbd>
              </Button>
              <Button variant="ghost" onClick={() => decide({ action: "skip" })} className="flex-1 px-3 sm:flex-none sm:px-4" aria-keyshortcuts="s">
                <SkipForward /> Skip <kbd className="ml-1 hidden rounded bg-muted px-1 font-mono text-[10px] sm:inline">S</kbd>
              </Button>
              <Button variant="ghost" onClick={undo} disabled={!pendingId} className="ml-auto px-3" aria-keyshortcuts="u" aria-label="Undo">
                <Undo2 /> <span className="hidden sm:inline">Undo</span>
              </Button>
            </div>
          </Card>
        </div>
      )}
      <ShortcutsDialog open={helpOpen} onOpenChange={setHelpOpen} />
    </div>
  );
}
