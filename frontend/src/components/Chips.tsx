import { Text } from "@/components/Text";
import { cn } from "@/lib/utils";

/** User-content chips (topics, entities). Each chip isolates its own direction. */
export function Chips({ items, max, className, variant = "default" }: { items: string[]; max?: number; className?: string; variant?: "default" | "muted" | "negative" }) {
  if (!items.length) return <span className="text-sm text-muted-foreground">—</span>;
  const shown = max ? items.slice(0, max) : items;
  const rest = items.length - shown.length;
  return (
    <ul className={cn("flex flex-wrap gap-1.5", className)}>
      {shown.map((t) => (
        <li
          key={t}
          className={cn(
            "max-w-full rounded-full border px-2 py-0.5 text-xs",
            variant === "default" && "bg-secondary/60 text-secondary-foreground",
            variant === "muted" && "text-muted-foreground",
            variant === "negative" && "border-dashed text-muted-foreground line-through decoration-muted-foreground/40",
          )}
        >
          <Text value={t} lines={1} />
        </li>
      ))}
      {rest > 0 && <li className="rounded-full px-1.5 py-0.5 text-xs text-muted-foreground">+{rest}</li>}
    </ul>
  );
}
