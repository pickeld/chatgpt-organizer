import { Bot, ChevronDown, ChevronUp, UserRound, Wrench } from "lucide-react";
import { forwardRef, useState } from "react";

import type { Msg } from "@/api/types";
import { Text } from "@/components/Text";
import { fmtDateTime } from "@/lib/format";
import { cn } from "@/lib/utils";

const COLLAPSE_AT = 700;

const ROLE_LABEL: Record<string, string> = { user: "You", assistant: "ChatGPT", system: "System", tool: "Tool" };

/**
 * One message. Bubbles align by role (user at the end, assistant at the start) while the text direction follows the
 * content (dir="auto"), so a Hebrew user message is right-to-left inside a right-aligned bubble.
 */
export const MessageBubble = forwardRef<HTMLLIElement, { msg: Msg; highlighted?: boolean }>(({ msg, highlighted }, ref) => {
  const long = msg.text.length > COLLAPSE_AT;
  const [expanded, setExpanded] = useState(!long);
  const isUser = msg.role === "user";
  const Icon = isUser ? UserRound : msg.role === "tool" ? Wrench : Bot;
  return (
    <li
      ref={ref}
      id={`msg-${msg.id}`}
      tabIndex={-1}
      className={cn("flex scroll-mt-24 gap-2.5 focus:outline-none", isUser ? "flex-row-reverse" : "flex-row")}
      aria-label={`${ROLE_LABEL[msg.role] ?? msg.role} message`}
    >
      <div
        className={cn(
          "mt-1 flex size-7 shrink-0 items-center justify-center rounded-full",
          isUser ? "bg-primary text-primary-foreground" : "bg-muted text-muted-foreground",
        )}
        aria-hidden="true"
      >
        <Icon className="size-3.5" />
      </div>
      <div className={cn("flex min-w-0 max-w-[85%] flex-col gap-1", isUser ? "items-end" : "items-start")}>
        <div
          className={cn(
            "min-w-0 max-w-full rounded-2xl px-3.5 py-2.5 text-sm leading-relaxed shadow-sm transition-shadow",
            isUser ? "rounded-tr-sm bg-primary/10" : "rounded-tl-sm border bg-card",
            highlighted && "animate-flash ring-2 ring-warning",
          )}
        >
          <Text value={msg.text} as="div" className={cn("whitespace-pre-wrap", !expanded && "line-clamp-[10]")} fallback="(empty message)" />
          {long && (
            <button
              type="button"
              onClick={() => setExpanded((e) => !e)}
              className="mt-1.5 inline-flex items-center gap-1 text-xs font-medium text-primary hover:underline"
              aria-expanded={expanded}
            >
              {expanded ? (
                <>
                  Show less <ChevronUp className="size-3" />
                </>
              ) : (
                <>
                  Show full message <ChevronDown className="size-3" />
                </>
              )}
            </button>
          )}
        </div>
        <p className="px-1 text-[11px] text-muted-foreground">
          {ROLE_LABEL[msg.role] ?? msg.role}
          {msg.created_at ? ` · ${fmtDateTime(msg.created_at)}` : ""}
        </p>
      </div>
    </li>
  );
});
MessageBubble.displayName = "MessageBubble";

export function MessageThread({ messages, highlightedId }: { messages: Msg[]; highlightedId?: string | null }) {
  if (!messages.length) return <p className="text-sm text-muted-foreground">No messages on the active branch.</p>;
  return (
    <ol className="space-y-4" aria-label="Messages">
      {messages.map((m) => (
        <MessageBubble key={`${m.id}-${highlightedId === m.id ? "hl" : ""}`} msg={m} highlighted={highlightedId === m.id} />
      ))}
    </ol>
  );
}

