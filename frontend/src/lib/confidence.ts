import type { ClassificationResult } from "@/api/types";

/** Displayed confidence: calibrated when available, else the raw score (always labelled as such). */
export function resultConfidence(r: Pick<ClassificationResult, "calibrated_confidence" | "raw_score">): {
  value: number | null;
  basis: "calibrated" | "raw";
} {
  return r.calibrated_confidence !== null && r.calibrated_confidence !== undefined
    ? { value: r.calibrated_confidence, basis: "calibrated" }
    : { value: r.raw_score, basis: "raw" };
}
