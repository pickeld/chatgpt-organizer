import { Command } from "cmdk";
import { CornerDownLeft, Loader2, MessageSquare, Search } from "lucide-react";
import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";

import { useSearch } from "@/api/queries";
import { DecisionBadge, ProvisionalBadge } from "@/components/badges";
import { Text } from "@/components/Text";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { useDebounced } from "@/hooks/useDebounced";
import { isTypingTarget } from "@/hooks/useHotkeys";

import { NAV_GROUPS } from "./nav";

/** Global search (semantic + lexical via /api/search) and page jumps. Opens with ⌘K / Ctrl+K or "/". */
export function SearchCommand() {
  const [open, setOpen] = useState(false);
  const [q, setQ] = useState("");
  const debounced = useDebounced(q, 200);
  const { data, isFetching, isError } = useSearch(open ? debounced : "");
  const navigate = useNavigate();

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.key === "k" && (e.metaKey || e.ctrlKey)) || (e.key === "/" && !isTypingTarget(e.target) && !e.metaKey && !e.ctrlKey)) {
        e.preventDefault();
        setOpen((o) => !o);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const go = (to: string) => {
    setOpen(false);
    setQ("");
    navigate(to);
  };

  const pages = NAV_GROUPS.flatMap((g) => g.items).filter((i) => !q || i.label.toLowerCase().includes(q.toLowerCase()));
  const results = debounced.trim().length >= 2 ? (data?.items ?? []) : [];

  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="flex h-9 w-full max-w-md items-center gap-2 rounded-md border border-input bg-muted/40 px-3 text-sm text-muted-foreground shadow-sm transition-colors hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        aria-label="Search conversations"
      >
        <Search className="size-4 shrink-0" aria-hidden="true" />
        <span className="flex-1 truncate text-start">Search conversations…</span>
        <kbd className="hidden rounded border bg-background px-1.5 font-mono text-[10px] sm:inline">⌘K</kbd>
      </button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-w-xl gap-0 overflow-hidden p-0" hideClose>
          <DialogTitle className="sr-only">Search</DialogTitle>
          <DialogDescription className="sr-only">Search conversations by meaning or words, or jump to a page.</DialogDescription>
          <Command shouldFilter={false} label="Search" className="flex flex-col">
            <div className="flex items-center gap-2 border-b px-3">
              <Search className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
              <Command.Input
                value={q}
                onValueChange={setQ}
                placeholder="Search in Hebrew or English…"
                className="h-12 w-full bg-transparent text-sm outline-none placeholder:text-muted-foreground"
                dir="auto"
              />
              {isFetching && <Loader2 className="size-4 animate-spin text-muted-foreground" aria-label="Searching" />}
            </div>
            <Command.List className="max-h-[60vh] overflow-y-auto p-2 scrollbar-thin">
              <Command.Empty className="px-3 py-8 text-center text-sm text-muted-foreground">
                {isError ? "Search failed. Is the backend running?" : q.trim().length < 2 ? "Type at least 2 characters." : "No conversations found."}
              </Command.Empty>
              {results.length > 0 && (
                <Command.Group heading="Conversations" className="text-xs text-muted-foreground [&_[cmdk-group-heading]]:px-2 [&_[cmdk-group-heading]]:py-1.5">
                  {results.map((r) => (
                    <Command.Item
                      key={r.id}
                      value={`conv-${r.id}`}
                      onSelect={() => go(`/conversations/${encodeURIComponent(r.id)}`)}
                      className="flex cursor-pointer items-center gap-3 rounded-md px-2 py-2 text-sm text-foreground aria-selected:bg-accent"
                    >
                      <MessageSquare className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                      <div className="min-w-0 flex-1">
                        <Text value={r.title} fallback="Untitled" lines={1} className="block font-medium" />
                        <span className="block truncate text-xs text-muted-foreground">
                          <Text value={r.current_project_name} fallback="Unassigned" />
                        </span>
                      </div>
                      <ProvisionalBadge provisional={r.provisional} />
                      <DecisionBadge decision={r.decision} />
                    </Command.Item>
                  ))}
                </Command.Group>
              )}
              {pages.length > 0 && (
                <Command.Group heading="Go to" className="text-xs text-muted-foreground [&_[cmdk-group-heading]]:px-2 [&_[cmdk-group-heading]]:py-1.5">
                  {pages.map((p) => (
                    <Command.Item
                      key={p.to}
                      value={`page-${p.to}`}
                      onSelect={() => go(p.to)}
                      className="flex cursor-pointer items-center gap-3 rounded-md px-2 py-2 text-sm text-foreground aria-selected:bg-accent"
                    >
                      <p.icon className="size-4 text-muted-foreground" aria-hidden="true" />
                      <span className="flex-1">{p.label}</span>
                      <CornerDownLeft className="size-3.5 text-muted-foreground" aria-hidden="true" />
                    </Command.Item>
                  ))}
                </Command.Group>
              )}
            </Command.List>
          </Command>
        </DialogContent>
      </Dialog>
    </>
  );
}
