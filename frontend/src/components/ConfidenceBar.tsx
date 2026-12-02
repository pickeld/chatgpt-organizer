import type { ConfidenceBasis } from "@/api/types";
import { Tooltip } from "@/components/ui/tooltip";
import { fmtPercent } from "@/lib/format";
import { cn } from "@/lib/utils";

interface ConfidenceBarProps {
  /** Calibrated confidence when available, otherwise the raw score (say which with `basis`). */
  value: number | null | undefined;
  basis?: ConfidenceBasis;
  className?: string;
  showValue?: boolean;
  /** Marker for the auto-move threshold (0..1). */
  threshold?: number;
}

function tone(v: number): string {
  if (v >= 0.9) return "bg-success";
  if (v >= 0.7) return "bg-warning";
  return "bg-muted-foreground/50";
}

/** Small horizontal meter. Raw (uncalibrated) scores are drawn striped: they are not probabilities. */
export function ConfidenceBar({ value, basis = "raw", className, showValue = true, threshold }: ConfidenceBarProps) {
  const known = value !== null && value !== undefined && !Number.isNaN(value);
  const pct = known ? Math.round(Math.min(1, Math.max(0, value)) * 100) : 0;
  const label = known ? `${basis === "raw" ? "Raw score" : "Calibrated confidence"} ${fmtPercent(value)}` : "Confidence unknown";
  return (
    <Tooltip content={basis === "raw" && known ? `${label}. Uncalibrated: not a probability until the release gate passes.` : label}>
      <div className={cn("flex min-w-[88px] items-center gap-2", className)}>
        <div
          className="relative h-1.5 flex-1 overflow-hidden rounded-full bg-muted"
          role="meter"
          aria-label={label}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={known ? pct : undefined}
        >
          {known && (
            <div
              className={cn("h-full rounded-full", tone(value), basis === "raw" && "bg-[length:6px_6px] bg-[linear-gradient(135deg,rgba(255,255,255,.35)_25%,transparent_25%,transparent_50%,rgba(255,255,255,.35)_50%,rgba(255,255,255,.35)_75%,transparent_75%)]")}
              style={{ width: `${pct}%` }}
            />
          )}
          {threshold !== undefined && (
            <div className="absolute inset-y-0 w-px bg-foreground/60" style={{ left: `${threshold * 100}%` }} aria-hidden="true" />
          )}
        </div>
        {showValue && <span className="tabular w-9 text-right text-xs text-muted-foreground">{known ? `${pct}%` : "—"}</span>}
      </div>
    </Tooltip>
  );
}
