import { binConfidences, emptyBins, toChartBins, totalCount } from "./histogram";

describe("binConfidences", () => {
  it("creates 10 equal bins with clean edges", () => {
    const bins = emptyBins();
    expect(bins).toHaveLength(10);
    expect(bins[0]).toEqual({ lo: 0, hi: 0.1, count: 0 });
    expect(bins[3]).toEqual({ lo: 0.3, hi: 0.4, count: 0 });
    expect(bins[9]).toEqual({ lo: 0.9, hi: 1, count: 0 });
  });

  it("puts values on a boundary in the upper bin and 1.0 in the last bin", () => {
    const bins = binConfidences([0, 0.1, 0.7, 0.9, 0.99, 1]);
    expect(bins[0]?.count).toBe(1); // 0
    expect(bins[1]?.count).toBe(1); // 0.1
    expect(bins[7]?.count).toBe(1); // 0.7 (floating point 0.7*10 = 7.000000000000001)
    expect(bins[9]?.count).toBe(3); // 0.9, 0.99, 1.0
  });

  it("ignores unknown values instead of counting them as zero", () => {
    const bins = binConfidences([null, undefined, Number.NaN, 0.55]);
    expect(totalCount(bins)).toBe(1);
    expect(bins[5]?.count).toBe(1);
  });

  it("clamps out-of-range scores", () => {
    const bins = binConfidences([-0.2, 1.4]);
    expect(bins[0]?.count).toBe(1);
    expect(bins[9]?.count).toBe(1);
  });

  it("supports other bin counts and rejects invalid ones", () => {
    expect(binConfidences([0.24, 0.26], 4).map((b) => b.count)).toEqual([1, 1, 0, 0]);
    expect(() => binConfidences([], 0)).toThrow(RangeError);
    expect(() => binConfidences([], 2.5)).toThrow(RangeError);
  });
});

describe("toChartBins", () => {
  it("fills gaps on the standard grid and sorts bins", () => {
    const out = toChartBins([
      { lo: 0.9, hi: 1, count: 4 },
      { lo: 0.2, hi: 0.3, count: 1 },
    ]);
    expect(out).toHaveLength(10);
    expect(out[2]).toMatchObject({ count: 1, label: "0.2–0.3" });
    expect(out[9]).toMatchObject({ count: 4, label: "0.9–1.0" });
    expect(totalCount(out)).toBe(5);
  });

  it("keeps a non-standard binning as given", () => {
    const out = toChartBins([
      { lo: 0.5, hi: 1, count: 2 },
      { lo: 0, hi: 0.5, count: 3 },
    ]);
    expect(out.map((b) => b.label)).toEqual(["0.0–0.5", "0.5–1.0"]);
  });

  it("handles missing data", () => {
    expect(toChartBins(null)).toHaveLength(10);
    expect(totalCount(toChartBins(undefined))).toBe(0);
  });
});
