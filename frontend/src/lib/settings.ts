import { AUTO_MOVE_HARD_MINIMUM } from "@/api/types";

export interface ThresholdForm {
  auto_move_threshold: string;
  review_threshold: string;
  minimum_candidate_margin: string;
  interval_minutes: string;
}

export type ThresholdErrors = Partial<Record<keyof ThresholdForm, string>>;

function num(v: string): number | null {
  if (v.trim() === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

/**
 * Client-side validation mirroring the backend rules: the auto-move threshold can never go below the 0.90 hard
 * minimum, thresholds are probabilities, the review threshold sits below the auto-move threshold.
 */
export function validateThresholds(f: ThresholdForm): ThresholdErrors {
  const errors: ThresholdErrors = {};
  const auto = num(f.auto_move_threshold);
  const review = num(f.review_threshold);
  const margin = num(f.minimum_candidate_margin);
  const interval = num(f.interval_minutes);

  if (auto === null) errors.auto_move_threshold = "Enter a number between 0.90 and 1.";
  else if (auto < AUTO_MOVE_HARD_MINIMUM) errors.auto_move_threshold = "Cannot be below 0.90: that is the hard minimum for automatic moves.";
  else if (auto > 1) errors.auto_move_threshold = "Cannot be above 1.";

  if (review === null) errors.review_threshold = "Enter a number between 0 and 1.";
  else if (review < 0 || review > 1) errors.review_threshold = "Must be between 0 and 1.";
  else if (auto !== null && review >= auto) errors.review_threshold = "Must be below the auto-move threshold.";

  if (margin === null) errors.minimum_candidate_margin = "Enter a number between 0 and 1.";
  else if (margin < 0 || margin > 1) errors.minimum_candidate_margin = "Must be between 0 and 1.";

  if (interval === null || !Number.isInteger(interval)) errors.interval_minutes = "Enter whole minutes.";
  else if (interval < 5) errors.interval_minutes = "At least 5 minutes.";
  else if (interval > 7 * 24 * 60) errors.interval_minutes = "At most one week.";

  return errors;
}
