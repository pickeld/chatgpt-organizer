import { ChevronRight } from "lucide-react";
import { Link } from "react-router-dom";

import type { ConvRow } from "@/api/types";
import { DecisionBadge, LanguageBadge, ProvisionalBadge } from "@/components/badges";
import { Text } from "@/components/Text";
import { fmtRelative } from "@/lib/format";

/** Compact list of conversations linking to their detail pages. */
export function ConversationList({ items, empty = "None." }: { items: ConvRow[]; empty?: string }) {
  if (!items.length) return <p className="text-sm text-muted-foreground">{empty}</p>;
  return (
    <ul className="-mx-2 divide-y">
      {items.map((c) => (
        <li key={c.id}>
          <Link to={`/conversations/${encodeURIComponent(c.id)}`} className="flex items-center gap-3 rounded-md px-2 py-2.5 transition-colors hover:bg-accent/60">
            <div className="min-w-0 flex-1">
              <Text value={c.title} fallback="Untitled" lines={1} className="block text-sm font-medium" />
              <p className="text-xs text-muted-foreground">
                {c.message_count} messages · {fmtRelative(c.updated_at)}
              </p>
            </div>
            <LanguageBadge language={c.language} />
            <ProvisionalBadge provisional={c.provisional} />
            <DecisionBadge decision={c.decision} />
            <ChevronRight className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
          </Link>
        </li>
      ))}
    </ul>
  );
}
