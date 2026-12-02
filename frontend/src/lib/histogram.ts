import type { HistogramBin } from "@/api/types";

export const DEFAULT_BIN_COUNT = 10;

/**
 * Bin confidence values in [0, 1] into `count` equal-width bins. Nulls/NaN are ignored (unknown is not 0),
 * values outside [0, 1] are clamped, and 1.0 lands in the last bin (bins are [lo, hi) except the last, which is
 * [lo, hi]). Bin edges are rounded to avoid floating point noise (0.30000000000000004).
 */
export function binConfidences(values: ReadonlyArray<number | null | undefined>, count = DEFAULT_BIN_COUNT): HistogramBin[] {
  if (!Number.isInteger(count) || count <= 0) throw new RangeError("bin count must be a positive integer");
  const bins = emptyBins(count);
  for (const v of values) {
    if (v === null || v === undefined || Number.isNaN(v)) continue;
    const x = Math.min(1, Math.max(0, v));
    const idx = Math.min(count - 1, Math.floor(x * count + 1e-9));
    const bin = bins[idx];
    if (bin) bin.count += 1;
  }
  return bins;
}

export function emptyBins(count = DEFAULT_BIN_COUNT): HistogramBin[] {
  return Array.from({ length: count }, (_, i) => ({ lo: round(i / count), hi: round((i + 1) / count), count: 0 }));
}

/**
 * Normalise bins from the API for charting: sorted by `lo`, missing ranges of the standard 10-bin grid filled with
 * zero-count bins only when the API used that grid, and a display label per bin ("0.9–1.0").
 */
export function toChartBins(bins: ReadonlyArray<HistogramBin> | null | undefined): Array<HistogramBin & { label: string }> {
  const sorted = [...(bins ?? [])].sort((a, b) => a.lo - b.lo);
  let out: HistogramBin[] = sorted;
  const grid = emptyBins();
  const onGrid = sorted.every((b) => grid.some((g) => approx(g.lo, b.lo) && approx(g.hi, b.hi)));
  if (onGrid) out = grid.map((g) => sorted.find((b) => approx(b.lo, g.lo)) ?? g);
  return out.map((b) => ({ ...b, label: `${b.lo.toFixed(1)}–${b.hi.toFixed(1)}` }));
}

export function totalCount(bins: ReadonlyArray<HistogramBin>): number {
  return bins.reduce((acc, b) => acc + b.count, 0);
}

function round(n: number): number {
  return Math.round(n * 1e6) / 1e6;
}

function approx(a: number, b: number): boolean {
  return Math.abs(a - b) < 1e-6;
}
