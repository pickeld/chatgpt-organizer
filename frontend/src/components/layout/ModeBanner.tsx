import { ShieldAlert, ShieldCheck } from "lucide-react";
import { Link } from "react-router-dom";

import { useStatus } from "@/api/queries";
import type { Mode } from "@/api/types";
import { Badge } from "@/components/ui/badge";
import { Tooltip } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";

const COPY: Record<Mode, { short: string; long: string }> = {
  dry_run: {
    short: "Dry run",
    long: "Dry run — nothing is changed in ChatGPT; apply the checklist manually.",
  },
  live: {
    short: "LIVE",
    long: "LIVE — eligible operations may be applied to your ChatGPT account automatically.",
  },
};

/** Persistent strip under the top bar: dry-run (amber) vs live (red) must never be confused. */
export function ModeBanner() {
  const { data } = useStatus();
  if (!data) return null;
  const live = data.mode === "live";
  const Icon = live ? ShieldAlert : ShieldCheck;
  return (
    <div
      role="status"
      data-mode={data.mode}
      className={cn(
        "flex items-center gap-2 border-b px-4 py-1.5 text-xs font-medium sm:px-6",
        live ? "border-destructive/40 bg-destructive text-destructive-foreground" : "border-warning/30 bg-warning/15 text-amber-900 dark:text-amber-200",
      )}
    >
      <Icon className="size-3.5 shrink-0" aria-hidden="true" />
      <span className="min-w-0 flex-1 sm:truncate">{COPY[data.mode].long}</span>
      <Link to="/plan" className="hidden shrink-0 underline-offset-2 hover:underline sm:inline">
        {live ? "Review plan" : "Open checklist"}
      </Link>
    </div>
  );
}

export function ModeBadge() {
  const { data } = useStatus();
  if (!data) return null;
  const live = data.mode === "live";
  return (
    <Tooltip content={COPY[data.mode].long}>
      <Badge
        variant={live ? "destructive" : "warning"}
        className={cn("h-6 px-2", live && "border-destructive bg-destructive text-destructive-foreground")}
        data-testid="mode-badge"
      >
        {live ? <ShieldAlert aria-hidden="true" /> : <ShieldCheck aria-hidden="true" />}
        {COPY[data.mode].short}
      </Badge>
    </Tooltip>
  );
}
