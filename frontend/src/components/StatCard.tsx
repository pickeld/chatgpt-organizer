import type { ReactNode } from "react";
import { Link } from "react-router-dom";

import { Card } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { fmtCount } from "@/lib/format";
import { cn } from "@/lib/utils";

interface StatCardProps {
  label: string;
  value: number | null | undefined;
  icon?: ReactNode;
  hint?: ReactNode;
  to?: string;
  loading?: boolean;
  tone?: "default" | "warning" | "destructive" | "success";
}

const TONE = {
  default: "text-muted-foreground",
  warning: "text-amber-600 dark:text-amber-400",
  destructive: "text-destructive",
  success: "text-success",
} as const;

/** A single real count. Unknown values render as "—", never as a placeholder number. */
export function StatCard({ label, value, icon, hint, to, loading, tone = "default" }: StatCardProps) {
  const body = (
    <Card className={cn("h-full p-4 transition-colors", to && "hover:border-primary/40 hover:bg-accent/40")}>
      <div className="flex items-center justify-between gap-2">
        <p className="text-xs font-medium text-muted-foreground">{label}</p>
        {icon && <span className={cn("[&_svg]:size-4", TONE[tone])} aria-hidden="true">{icon}</span>}
      </div>
      {loading ? (
        <Skeleton className="mt-2 h-7 w-16" />
      ) : (
        <p className="tabular mt-1.5 text-2xl font-semibold tracking-tight" data-testid={`stat-${label}`}>
          {fmtCount(value)}
        </p>
      )}
      {hint && <div className="mt-1 line-clamp-2 text-xs text-muted-foreground">{hint}</div>}
    </Card>
  );
  return to ? (
    <Link to={to} className="block rounded-xl focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" aria-label={`${label}: ${fmtCount(value)}`}>
      {body}
    </Link>
  ) : (
    body
  );
}
