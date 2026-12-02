import { Link } from "react-router-dom";

import { Text } from "@/components/Text";
import { cn } from "@/lib/utils";

/** A project name (user content) linking to its page. `null` id = Unassigned. */
export function ProjectName({
  id,
  name,
  link = true,
  className,
  emptyLabel = "Unassigned",
}: {
  id: string | null | undefined;
  name: string | null | undefined;
  link?: boolean;
  className?: string;
  emptyLabel?: string;
}) {
  if (!id) return <span className={cn("text-muted-foreground", className)}>{emptyLabel}</span>;
  if (id === "NO_MATCH") return <span className={cn("italic text-muted-foreground", className)}>No match</span>;
  const text = <Text value={name} fallback={id} lines={1} />;
  if (!link) return <span className={cn("min-w-0", className)}>{text}</span>;
  return (
    <Link to={`/projects/${encodeURIComponent(id)}`} className={cn("min-w-0 font-medium hover:underline", className)}>
      {text}
    </Link>
  );
}
