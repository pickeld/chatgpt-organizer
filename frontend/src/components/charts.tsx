import {
  Bar,
  BarChart,
  CartesianGrid,
  ComposedChart,
  Line,
  ResponsiveContainer,
  Scatter,
  Tooltip as RTooltip,
  XAxis,
  YAxis,
} from "recharts";

import type { ConfidenceBasis, Decision, HistogramBin, Language, ReliabilityBin } from "@/api/types";
import { fmtCount, fmtPercent } from "@/lib/format";
import { toChartBins, totalCount } from "@/lib/histogram";
import { DECISION_META, DECISION_ORDER, LANGUAGE_META } from "@/lib/labels";
import { cn } from "@/lib/utils";

const AXIS = { fontSize: 11, fill: "hsl(var(--muted-foreground))" };

function TooltipBox({ title, rows }: { title: string; rows: Array<[string, string]> }) {
  return (
    <div className="rounded-md border bg-popover px-3 py-2 text-xs text-popover-foreground shadow-md">
      <p className="mb-1 font-medium">{title}</p>
      {rows.map(([k, v]) => (
        <p key={k} className="flex justify-between gap-4 text-muted-foreground">
          <span>{k}</span>
          <span className="tabular font-medium text-foreground">{v}</span>
        </p>
      ))}
    </div>
  );
}

/** Distribution of classification confidence (10 bins). The basis (raw vs calibrated) is always labelled. */
export function ConfidenceHistogram({ bins, basis, height = 260 }: { bins: HistogramBin[]; basis: ConfidenceBasis; height?: number }) {
  const data = toChartBins(bins);
  const total = totalCount(data);
  return (
    <figure className="space-y-2">
      <figcaption className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <span>
          {basis === "calibrated" ? "Calibrated confidence" : "Raw scores (uncalibrated — not probabilities)"} · {fmtCount(total)} results
        </span>
      </figcaption>
      <div style={{ height }} role="img" aria-label={`Confidence histogram: ${data.map((b) => `${b.label}: ${b.count}`).join(", ")}`}>
        <ResponsiveContainer width="100%" height="100%">
          <BarChart data={data} margin={{ top: 4, right: 4, bottom: 0, left: -24 }} barCategoryGap={2}>
            <CartesianGrid vertical={false} stroke="hsl(var(--chart-grid))" />
            <XAxis dataKey="lo" tickFormatter={(v: number) => v.toFixed(1)} tick={AXIS} tickLine={false} axisLine={false} interval={1} />
            <YAxis allowDecimals={false} tick={AXIS} tickLine={false} axisLine={false} width={48} />
            <RTooltip
              cursor={{ fill: "hsl(var(--muted))" }}
              content={({ active, payload }) => {
                const p = active ? (payload?.[0]?.payload as (HistogramBin & { label: string }) | undefined) : undefined;
                return p ? <TooltipBox title={`Score ${p.label}`} rows={[["Conversations", fmtCount(p.count)]]} /> : null;
              }}
            />
            <Bar dataKey="count" fill="hsl(var(--chart-1))" radius={[4, 4, 0, 0]} isAnimationActive={false} />
          </BarChart>
        </ResponsiveContainer>
      </div>
    </figure>
  );
}

/** Horizontal bar list of decisions: each bar labelled with its name and count (identity is never color-alone). */
export function DecisionBars({ decisions, onSelect }: { decisions: Partial<Record<Decision, number>>; onSelect?: (d: Decision) => void }) {
  const total = DECISION_ORDER.reduce((acc, d) => acc + (decisions[d] ?? 0), 0);
  const max = Math.max(1, ...DECISION_ORDER.map((d) => decisions[d] ?? 0));
  return (
    <ul className="space-y-2.5" aria-label="Decisions">
      {DECISION_ORDER.map((d) => {
        const n = decisions[d] ?? 0;
        const meta = DECISION_META[d];
        const inner = (
          <>
            <div className="flex items-center justify-between gap-2 text-sm">
              <span className="flex items-center gap-2">
                <span className="size-2.5 rounded-sm" style={{ background: meta.color }} aria-hidden="true" />
                {meta.label}
              </span>
              <span className="tabular text-muted-foreground">
                <span className="font-medium text-foreground">{fmtCount(n)}</span>
                {total > 0 && <span className="ml-1.5 text-xs">{fmtPercent(n / total)}</span>}
              </span>
            </div>
            <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-muted">
              <div className="h-full rounded-full" style={{ width: `${(n / max) * 100}%`, background: meta.color }} />
            </div>
          </>
        );
        return (
          <li key={d}>
            {onSelect ? (
              <button type="button" onClick={() => onSelect(d)} className="w-full rounded-md p-1 text-start transition-colors hover:bg-accent/60" title={meta.description}>
                {inner}
              </button>
            ) : (
              <div className="p-1">{inner}</div>
            )}
          </li>
        );
      })}
    </ul>
  );
}

/** Segmented bar of conversation languages with a labelled legend. */
export function LanguageSplit({ languages, className }: { languages: Partial<Record<Language, number>>; className?: string }) {
  const order: Language[] = ["he", "en", "mixed", "unknown"];
  const total = order.reduce((acc, l) => acc + (languages[l] ?? 0), 0);
  return (
    <div className={cn("space-y-3", className)}>
      <div className="flex h-3 gap-0.5 overflow-hidden rounded-full bg-muted" role="img" aria-label={order.map((l) => `${LANGUAGE_META[l].label} ${languages[l] ?? 0}`).join(", ")}>
        {total > 0 &&
          order.map((l) => {
            const n = languages[l] ?? 0;
            return n > 0 ? <div key={l} style={{ width: `${(n / total) * 100}%`, background: LANGUAGE_META[l].color }} title={`${LANGUAGE_META[l].label}: ${n}`} /> : null;
          })}
      </div>
      <ul className="grid grid-cols-2 gap-x-4 gap-y-1.5 text-sm">
        {order.map((l) => (
          <li key={l} className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-2">
              <span className="size-2.5 rounded-sm" style={{ background: LANGUAGE_META[l].color }} aria-hidden="true" />
              {LANGUAGE_META[l].label}
            </span>
            <span className="tabular text-muted-foreground">
              {fmtCount(languages[l] ?? 0)}
              {total > 0 && <span className="ml-1 text-xs">({fmtPercent((languages[l] ?? 0) / total)})</span>}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Reliability diagram: predicted confidence vs observed accuracy, with the perfect-calibration diagonal. */
export function ReliabilityDiagram({ bins, height = 280 }: { bins: ReliabilityBin[]; height?: number }) {
  const points = bins
    .filter((b) => b.count > 0 && b.mean_confidence !== null && b.accuracy !== null)
    .map((b) => ({ x: b.mean_confidence as number, observed: b.accuracy as number, count: b.count, lo: b.lo, hi: b.hi }));
  const diagonal = [
    { x: 0, ideal: 0 },
    { x: 1, ideal: 1 },
  ];
  return (
    <figure className="space-y-2">
      <div style={{ height }} role="img" aria-label={`Reliability diagram: ${points.map((p) => `predicted ${fmtPercent(p.x)} observed ${fmtPercent(p.observed)} (n=${p.count})`).join("; ")}`}>
        <ResponsiveContainer width="100%" height="100%">
          <ComposedChart margin={{ top: 8, right: 12, bottom: 16, left: -8 }}>
            <CartesianGrid stroke="hsl(var(--chart-grid))" />
            <XAxis
              type="number"
              dataKey="x"
              domain={[0, 1]}
              ticks={[0, 0.2, 0.4, 0.6, 0.8, 1]}
              tickFormatter={(v: number) => fmtPercent(v)}
              tick={AXIS}
              tickLine={false}
              axisLine={false}
              label={{ value: "Predicted confidence", position: "insideBottom", offset: -10, style: AXIS }}
            />
            <YAxis
              type="number"
              domain={[0, 1]}
              ticks={[0, 0.2, 0.4, 0.6, 0.8, 1]}
              tickFormatter={(v: number) => fmtPercent(v)}
              tick={AXIS}
              tickLine={false}
              axisLine={false}
              width={52}
            />
            <RTooltip
              cursor={{ strokeDasharray: "3 3" }}
              content={({ active, payload }) => {
                const p = active ? (payload?.find((x) => x.dataKey === "observed")?.payload as (typeof points)[number] | undefined) : undefined;
                return p ? (
                  <TooltipBox
                    title={`Bin ${p.lo.toFixed(1)}–${p.hi.toFixed(1)}`}
                    rows={[
                      ["Predicted", fmtPercent(p.x, 1)],
                      ["Observed", fmtPercent(p.observed, 1)],
                      ["Samples", fmtCount(p.count)],
                    ]}
                  />
                ) : null;
              }}
            />
            <Line data={diagonal} dataKey="ideal" stroke="hsl(var(--muted-foreground))" strokeDasharray="4 4" strokeWidth={1.5} dot={false} isAnimationActive={false} name="Perfect calibration" />
            <Line data={points} dataKey="observed" stroke="hsl(var(--chart-1))" strokeWidth={2} dot={false} isAnimationActive={false} legendType="none" />
            <Scatter data={points} dataKey="observed" fill="hsl(var(--chart-1))" isAnimationActive={false} name="Observed accuracy" />
          </ComposedChart>
        </ResponsiveContainer>
      </div>
      <figcaption className="flex flex-wrap gap-4 text-xs text-muted-foreground">
        <span className="flex items-center gap-1.5">
          <span className="h-0.5 w-4 rounded bg-[hsl(var(--chart-1))]" aria-hidden="true" /> Observed accuracy per bin
        </span>
        <span className="flex items-center gap-1.5">
          <span className="w-4 border-t-2 border-dashed border-muted-foreground" aria-hidden="true" /> Perfect calibration
        </span>
      </figcaption>
    </figure>
  );
}
