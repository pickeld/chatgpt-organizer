/** Display metadata for enums coming from the backend. */
import type { BadgeProps } from "@/components/ui/badge";
import type { Decision, Language, SharingStatus, VerificationStatus } from "@/api/types";
import { humanize } from "@/lib/format";

type Variant = NonNullable<BadgeProps["variant"]>;

export const DECISION_META: Record<Decision, { label: string; variant: Variant; description: string; color: string }> = {
  AUTO_MOVE: {
    label: "Auto-move",
    variant: "success",
    description: "Every gate passed. Still only a plan item in dry-run.",
    color: "hsl(var(--chart-3))",
  },
  REVIEW: {
    label: "Review",
    variant: "warning",
    description: "Plausible match, but a gate failed (confidence, margin, verification or calibration). A human decides.",
    color: "hsl(var(--chart-2))",
  },
  ALREADY_CORRECT: {
    label: "Already correct",
    variant: "info",
    description: "Already in the predicted project. No operation.",
    color: "hsl(var(--chart-1))",
  },
  NO_CHANGE: {
    label: "No change",
    variant: "muted",
    description: "Confidence below the review threshold: left unchanged.",
    color: "hsl(var(--chart-4))",
  },
  NO_MATCH: {
    label: "No match",
    variant: "secondary",
    description: "No existing project fits. Left unchanged.",
    color: "hsl(var(--chart-6))",
  },
  BLOCKED: {
    label: "Blocked",
    variant: "destructive",
    description: "Missing content, unknown sharing, missing permissions or a stale snapshot.",
    color: "hsl(var(--chart-5))",
  },
};

/** Fixed display order (color follows the decision, never its rank). */
export const DECISION_ORDER: Decision[] = ["ALREADY_CORRECT", "REVIEW", "AUTO_MOVE", "NO_CHANGE", "NO_MATCH", "BLOCKED"];

export const VERIFICATION_META: Record<VerificationStatus, { label: string; variant: Variant; description: string }> = {
  PASS: { label: "Verified", variant: "success", description: "The independent verifier agrees with the leader." },
  FAIL: { label: "Verify failed", variant: "destructive", description: "The independent verifier picked something else." },
  UNSURE: { label: "Verifier unsure", variant: "warning", description: "The independent verifier was not confident." },
  SKIPPED: { label: "Not verified", variant: "muted", description: "Verification skipped (offline heuristic mode or not needed)." },
};

export const SHARING_META: Record<SharingStatus, { label: string; variant: Variant; description: string }> = {
  private: { label: "Private", variant: "secondary", description: "Only you can see this project." },
  shared: { label: "Shared", variant: "info", description: "Shared project: never changed without explicit approval." },
  unknown: { label: "Sharing unknown", variant: "outline", description: "The export does not say whether this project is shared." },
};

export const LANGUAGE_META: Record<Language, { label: string; short: string; color: string }> = {
  he: { label: "Hebrew", short: "HE", color: "hsl(var(--chart-1))" },
  en: { label: "English", short: "EN", color: "hsl(var(--chart-2))" },
  mixed: { label: "Mixed", short: "MIX", color: "hsl(var(--chart-3))" },
  unknown: { label: "Unknown", short: "?", color: "hsl(var(--muted-foreground) / 0.5)" },
};

export const FEATURE_LABELS: Record<string, string> = {
  semantic_alignment: "Semantic alignment",
  semantic: "Semantic alignment",
  intent_alignment: "User intent",
  intent: "User intent",
  llm_classification: "LLM classification",
  llm: "LLM classification",
  representative_similarity: "Representative chats",
  representative: "Representative chats",
  unique_entities: "Unique entities",
  entities: "Unique entities",
  title_similarity: "Title similarity",
  title: "Title similarity",
};

export const JOB_STAGE_LABELS: Record<string, string> = {
  upload: "Uploading",
  parse: "Reading the export",
  import: "Importing conversations",
  analyze: "Analysing conversations",
  embed: "Building embeddings",
  profile: "Profiling projects",
  name: "Proposing names",
  overlap: "Detecting overlaps",
  classify: "Classifying",
  plan: "Building the plan",
  split: "Splitting labels",
  fit: "Fitting the calibrator",
  evaluate: "Evaluating",
  gate: "Checking the release gate",
  inbox: "Checking the inbox",
  list: "Listing conversations",
  fetch: "Reading from ChatGPT",
  verify: "Verifying marked plan items",
  probe: "Checking the connection",
};

export function stageLabel(stage: string | null | undefined): string {
  if (!stage) return "Waiting";
  return JOB_STAGE_LABELS[stage] ?? humanize(stage);
}
