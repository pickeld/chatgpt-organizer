import { AlertTriangle, ArrowRight, Info, Quote } from "lucide-react";

import type { Candidate, ClassificationResult, Evidence, Msg } from "@/api/types";
import { NO_MATCH } from "@/api/types";
import { DecisionBadge, PROVISIONAL_HINT, ProvisionalBadge, VerificationBadge } from "@/components/badges";
import { ConfidenceBar } from "@/components/ConfidenceBar";
import { ProjectName } from "@/components/ProjectName";
import { Text } from "@/components/Text";
import { Badge } from "@/components/ui/badge";
import { Tooltip } from "@/components/ui/tooltip";
import { resultConfidence } from "@/lib/confidence";
import { fmtPercent, fmtScore, humanize } from "@/lib/format";
import { FEATURE_LABELS } from "@/lib/labels";
import { cn } from "@/lib/utils";

/** Current → target, confidence, runner-up, verification and the decision with its reasons ("why not auto"). */
export function ClassificationSummary({ result }: { result: ClassificationResult }) {
  const conf = resultConfidence(result);
  const margin = conf.value !== null && result.runner_up_confidence !== null ? conf.value - result.runner_up_confidence : null;
  const moving = result.target_project_id !== result.current_project_id;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <ProjectName id={result.current_project_id} name={result.current_project_name} />
        {moving ? (
          <>
            <ArrowRight className="size-4 shrink-0 text-muted-foreground" aria-label="suggested move to" />
            {result.target_project_id ? (
              <ProjectName id={result.target_project_id} name={result.target_project_name} className="font-semibold" />
            ) : (
              <span className="italic text-muted-foreground">No match</span>
            )}
          </>
        ) : (
          <Badge variant="info">already here</Badge>
        )}
        <span className="ms-auto flex flex-wrap items-center gap-1.5">
          <ProvisionalBadge provisional={result.provisional} />
          <DecisionBadge decision={result.decision} />
          <VerificationBadge status={result.verification_status} />
        </span>
      </div>
      {result.provisional && (
        <p className="text-xs text-muted-foreground" data-testid="provisional-note">
          {PROVISIONAL_HINT}
        </p>
      )}

      <dl className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
        <div className="col-span-2 space-y-1">
          <dt className="text-xs text-muted-foreground">
            Confidence <span className="text-[10px] uppercase tracking-wide">({conf.basis === "raw" ? "raw score, uncalibrated" : "calibrated"})</span>
          </dt>
          <dd>
            <ConfidenceBar value={conf.value} basis={conf.basis} threshold={0.9} />
          </dd>
        </div>
        <div className="space-y-1">
          <dt className="text-xs text-muted-foreground">Runner-up</dt>
          <dd className="min-w-0">
            {result.runner_up_project_id ? (
              <span className="flex items-center gap-1.5">
                <ProjectName id={result.runner_up_project_id} name={result.runner_up_project_name} className="min-w-0" />
                <span className="tabular text-xs text-muted-foreground">{fmtPercent(result.runner_up_confidence)}</span>
              </span>
            ) : (
              <span className="text-muted-foreground">—</span>
            )}
          </dd>
        </div>
        <div className="space-y-1">
          <dt className="text-xs text-muted-foreground">Margin</dt>
          <dd className="tabular">{margin === null ? "—" : fmtScore(margin)}</dd>
        </div>
      </dl>

      {result.decision_reasons.length > 0 && (
        <div className="rounded-lg border bg-muted/30 p-3">
          <p className="mb-1.5 flex items-center gap-1.5 text-xs font-medium">
            <Info className="size-3.5" aria-hidden="true" />
            {result.decision === "AUTO_MOVE" ? "Why it is eligible" : "Why it is not an automatic move"}
          </p>
          <ul className="list-disc space-y-0.5 pl-5 text-sm text-muted-foreground">
            {result.decision_reasons.map((r) => (
              <li key={r}>{r}</li>
            ))}
          </ul>
        </div>
      )}

      {result.reasoning_summary && (
        <div className="space-y-1">
          <p className="text-xs font-medium text-muted-foreground">Reasoning</p>
          <Text value={result.reasoning_summary} as="p" className="text-sm" />
        </div>
      )}
      {result.verifier_notes && (
        <div className="space-y-1">
          <p className="text-xs font-medium text-muted-foreground">Verifier notes</p>
          <Text value={result.verifier_notes} as="p" className="text-sm text-muted-foreground" />
        </div>
      )}
    </div>
  );
}

function FeatureBars({ features }: { features: Record<string, number> }) {
  const entries = Object.entries(features);
  if (!entries.length) return null;
  return (
    <dl className="grid grid-cols-1 gap-x-6 gap-y-1.5 sm:grid-cols-2">
      {entries.map(([k, v]) => (
        <div key={k} className="flex items-center gap-2 text-xs">
          <dt className="w-36 shrink-0 truncate text-muted-foreground" title={k}>
            {FEATURE_LABELS[k] ?? humanize(k)}
          </dt>
          <dd className="flex flex-1 items-center gap-2">
            <span className="h-1.5 flex-1 overflow-hidden rounded-full bg-muted" aria-hidden="true">
              <span className="block h-full rounded-full bg-[hsl(var(--chart-1))]" style={{ width: `${Math.max(0, Math.min(1, v)) * 100}%` }} />
            </span>
            <span className="tabular w-8 text-right">{fmtScore(v)}</span>
          </dd>
        </div>
      ))}
    </dl>
  );
}

/** Candidate projects with scores and a per-feature breakdown. */
export function CandidatesList({
  result,
  selectedId,
  onChoose,
  showFeatures = true,
}: {
  result: ClassificationResult;
  selectedId?: string | null;
  onChoose?: (c: Candidate, index: number) => void;
  showFeatures?: boolean;
}) {
  const candidates = result.candidates;
  if (!candidates.length) return <p className="text-sm text-muted-foreground">No candidates were retrieved.</p>;
  return (
    <ol className="space-y-2">
      {candidates.map((c, i) => {
        const isTarget = c.project_id === (result.target_project_id ?? NO_MATCH);
        const isRunner = c.project_id === result.runner_up_project_id;
        const selected = selectedId === c.project_id;
        const body = (
          <>
            <div className="flex flex-wrap items-center gap-2">
              {onChoose && i < 9 && (
                <kbd className="flex size-5 items-center justify-center rounded border bg-muted font-mono text-[10px]" aria-hidden="true">
                  {i + 1}
                </kbd>
              )}
              <span className="min-w-0 flex-1 text-sm">
                {c.project_id === NO_MATCH ? (
                  <span className="italic text-muted-foreground">No match (leave unchanged)</span>
                ) : (
                  <ProjectName id={c.project_id} name={c.project_name} link={!onChoose} className="font-medium" />
                )}
              </span>
              {isTarget && <Badge variant="default">Suggested</Badge>}
              {isRunner && <Badge variant="outline">Runner-up</Badge>}
              {c.is_current && <Badge variant="info">Current</Badge>}
              <Tooltip content={`Combined score ${fmtScore(c.combined_score)} · retrieval ${fmtScore(c.retrieval_score)}${c.llm_probability !== null ? ` · LLM ${fmtScore(c.llm_probability)}` : ""}`}>
                <span className="tabular w-12 text-right text-sm font-semibold">{fmtPercent(c.combined_score)}</span>
              </Tooltip>
            </div>
            {showFeatures && Object.keys(c.features).length > 0 && (
              <div className="mt-2.5">
                <FeatureBars features={c.features} />
              </div>
            )}
          </>
        );
        return (
          <li key={c.project_id}>
            {onChoose ? (
              <button
                type="button"
                onClick={() => onChoose(c, i)}
                aria-pressed={selected}
                className={cn(
                  "w-full rounded-lg border p-3 text-start transition-colors hover:border-primary/50 hover:bg-accent/40",
                  isTarget && "border-primary/40",
                  selected && "border-primary bg-primary/5",
                )}
              >
                {body}
              </button>
            ) : (
              <div className={cn("rounded-lg border p-3", isTarget && "border-primary/40 bg-primary/[0.03]")}>{body}</div>
            )}
          </li>
        );
      })}
    </ol>
  );
}

/** Evidence items; when a message is known, clicking scrolls to it. */
export function EvidenceList({ evidence, messages, onJump }: { evidence: Evidence[]; messages?: Msg[]; onJump?: (messageId: string) => void }) {
  if (!evidence.length) return <p className="text-sm text-muted-foreground">No evidence cited.</p>;
  return (
    <ul className="space-y-2">
      {evidence.map((e, i) => {
        const msg = messages?.find((m) => m.id === e.message_id);
        const known = Boolean(msg) || !messages;
        return (
          <li key={`${e.message_id}-${i}`}>
            <button
              type="button"
              disabled={!onJump || !known}
              onClick={() => onJump?.(e.message_id)}
              className="flex w-full gap-2.5 rounded-lg border p-2.5 text-start text-sm transition-colors enabled:hover:bg-accent/50 disabled:cursor-default"
            >
              <Quote className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
              <span className="min-w-0 flex-1 space-y-0.5">
                <Text value={e.reason} as="span" className="block" />
                {msg ? (
                  <Text value={msg.text} as="span" lines={1} className="block text-xs text-muted-foreground" />
                ) : messages ? (
                  <span className="block text-xs text-destructive">Cited message not found on the active branch</span>
                ) : null}
              </span>
              {onJump && known && <span className="shrink-0 self-center text-xs text-primary">Show</span>}
            </button>
          </li>
        );
      })}
    </ul>
  );
}

export function Contradictions({ items }: { items: string[] }) {
  if (!items.length) return <p className="text-sm text-muted-foreground">None found.</p>;
  return (
    <ul className="space-y-1.5">
      {items.map((c) => (
        <li key={c} className="flex gap-2 text-sm">
          <AlertTriangle className="mt-0.5 size-4 shrink-0 text-amber-600 dark:text-amber-400" aria-hidden="true" />
          <Text value={c} as="span" />
        </li>
      ))}
    </ul>
  );
}
