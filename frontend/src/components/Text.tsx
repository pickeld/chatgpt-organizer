import type { ElementType, HTMLAttributes } from "react";

import { cn } from "@/lib/utils";

interface TextProps extends HTMLAttributes<HTMLElement> {
  /** User content (title, message, summary, project name...). Hebrew, English or mixed. */
  value: string | null | undefined;
  /** Rendered (muted) when the value is unknown. */
  fallback?: string;
  /** Element to render. Default `bdi` (inline isolation); use `p`/`div` for blocks. */
  as?: ElementType;
  /** Clamp to N lines (1 = truncate with ellipsis). */
  lines?: 1 | 2 | 3;
}

const CLAMP = { 1: "truncate", 2: "line-clamp-2", 3: "line-clamp-3" } as const;

/**
 * Renders user content with `dir="auto"` and bidi isolation so Hebrew / English / mixed text gets its own direction
 * inside the LTR UI and never reorders surrounding labels.
 */
export function Text({ value, fallback = "—", as, lines, className, ...rest }: TextProps) {
  const Comp: ElementType = as ?? "bdi";
  const unknown = value === null || value === undefined || value === "";
  return (
    <Comp
      dir="auto"
      className={cn("user-text", lines && CLAMP[lines], lines === 1 && Comp === "bdi" && "inline-block max-w-full align-bottom", unknown && "text-muted-foreground", className)}
      title={lines && !unknown ? value : undefined}
      {...rest}
    >
      {unknown ? fallback : value}
    </Comp>
  );
}
