import { CircleCheck, CircleDashed, CircleHelp, CircleX, Globe2, Hourglass, Lock, Users } from "lucide-react";

import type { Decision, Language, SharingStatus, VerificationStatus } from "@/api/types";
import { Badge } from "@/components/ui/badge";
import { Tooltip } from "@/components/ui/tooltip";
import { DECISION_META, LANGUAGE_META, SHARING_META, VERIFICATION_META } from "@/lib/labels";
import { cn } from "@/lib/utils";

export function DecisionBadge({ decision, className }: { decision: Decision | null | undefined; className?: string }) {
  if (!decision) return <Badge variant="outline" className={className}>Unclassified</Badge>;
  const meta = DECISION_META[decision] ?? { label: decision, variant: "outline" as const, description: "" };
  return (
    <Tooltip content={meta.description}>
      <Badge variant={meta.variant} className={className} data-decision={decision}>
        {meta.label}
      </Badge>
    </Tooltip>
  );
}

export const PROVISIONAL_HINT =
  "Classified while a live sync was still reading. The final analysis after the sync replaces it and may change it; no plan item comes from it.";

/**
 * Marks a live sync preview. Nothing for final, legacy or unclassified results (an absent flag is `false`). Theme
 * colour tokens and logical spacing only, so it reads the same in light, dark and right-to-left layouts.
 */
export function ProvisionalBadge({ provisional, className }: { provisional: boolean | null | undefined; className?: string }) {
  if (!provisional) return null;
  return (
    <Tooltip content={PROVISIONAL_HINT}>
      <Badge variant="info" className={cn("shrink-0 border-dashed", className)} data-testid="provisional-badge">
        <Hourglass aria-hidden="true" />
        Provisional
      </Badge>
    </Tooltip>
  );
}

const VERIFY_ICON = { PASS: CircleCheck, FAIL: CircleX, UNSURE: CircleHelp, SKIPPED: CircleDashed } as const;

export function VerificationBadge({ status }: { status: VerificationStatus | null | undefined }) {
  if (!status) return null;
  const meta = VERIFICATION_META[status];
  const Icon = VERIFY_ICON[status];
  return (
    <Tooltip content={meta.description}>
      <Badge variant={meta.variant}>
        <Icon aria-hidden="true" />
        {meta.label}
      </Badge>
    </Tooltip>
  );
}

const SHARING_ICON = { private: Lock, shared: Users, unknown: CircleHelp } as const;

export function SharingBadge({ status }: { status: SharingStatus | null | undefined }) {
  const s: SharingStatus = status ?? "unknown";
  const meta = SHARING_META[s];
  const Icon = SHARING_ICON[s];
  return (
    <Tooltip content={meta.description}>
      <Badge variant={meta.variant}>
        <Icon aria-hidden="true" />
        {meta.label}
      </Badge>
    </Tooltip>
  );
}

export function LanguageBadge({ language, className }: { language: Language | null | undefined; className?: string }) {
  const meta = LANGUAGE_META[language ?? "unknown"];
  return (
    <Badge variant="outline" className={cn("font-mono text-[10px] tracking-wide", className)} title={meta.label} aria-label={`Language: ${meta.label}`}>
      <Globe2 aria-hidden="true" />
      {meta.short}
    </Badge>
  );
}

export function UnnamedBadge() {
  return (
    <Tooltip content="The ChatGPT export has no project names. Name it on the Import page or the project page.">
      <Badge variant="warning">Unnamed</Badge>
    </Tooltip>
  );
}
