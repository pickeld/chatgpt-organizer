import * as ProgressPrimitive from "@radix-ui/react-progress";
import { forwardRef, type ComponentPropsWithoutRef, type ElementRef } from "react";

import { cn } from "@/lib/utils";

interface ProgressProps extends ComponentPropsWithoutRef<typeof ProgressPrimitive.Root> {
  indicatorClassName?: string;
}

/**
 * Determinate for a number 0–100. `value={null}` is indeterminate: Radix then omits aria-valuenow (no made-up
 * percentage), and the bar slides, or holds still and dimmed under prefers-reduced-motion.
 */
export const Progress = forwardRef<ElementRef<typeof ProgressPrimitive.Root>, ProgressProps>(
  ({ className, value, indicatorClassName, ...props }, ref) => {
    const indeterminate = value === null || value === undefined;
    return (
      <ProgressPrimitive.Root ref={ref} value={value} className={cn("relative h-2 w-full overflow-hidden rounded-full bg-muted", className)} {...props}>
        <ProgressPrimitive.Indicator
          className={cn(
            "h-full rounded-full bg-primary",
            indeterminate
              ? "w-1/3 animate-progress-indeterminate motion-reduce:w-full motion-reduce:animate-none motion-reduce:opacity-40"
              : "w-full flex-1 transition-transform duration-500",
            indicatorClassName,
          )}
          style={indeterminate ? undefined : { transform: `translateX(-${100 - Math.min(100, Math.max(0, value))}%)` }}
        />
      </ProgressPrimitive.Root>
    );
  },
);
Progress.displayName = "Progress";
