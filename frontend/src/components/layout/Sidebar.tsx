import { FolderTree } from "lucide-react";
import { NavLink } from "react-router-dom";

import { useStats, useStatus } from "@/api/queries";
import { cn } from "@/lib/utils";

import { NAV_GROUPS } from "./nav";

export function Brand() {
  return (
    <div className="flex items-center gap-2.5 px-2">
      <div className="flex size-8 items-center justify-center rounded-lg bg-primary text-primary-foreground shadow-sm">
        <FolderTree className="size-4" aria-hidden="true" />
      </div>
      <div className="leading-tight">
        <p className="text-sm font-semibold">Organizer</p>
        <p className="text-[11px] text-muted-foreground">ChatGPT history</p>
      </div>
    </div>
  );
}

/** Navigation list; used by the desktop sidebar and the mobile sheet. */
export function SidebarNav({ onNavigate }: { onNavigate?: () => void }) {
  const { data: stats } = useStats();
  const { data: status } = useStatus();
  return (
    <nav aria-label="Main" className="flex flex-1 flex-col gap-5 overflow-y-auto px-3 py-4 scrollbar-thin">
      {NAV_GROUPS.map((group) => (
        <div key={group.label} className="space-y-0.5">
          <p className="px-2 pb-1 text-[11px] font-medium uppercase tracking-wider text-muted-foreground/80">{group.label}</p>
          {group.items.map((item) => {
            const count = stats && item.count ? item.count(stats) : 0;
            return (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.to === "/"}
                onClick={onNavigate}
                className={({ isActive }) =>
                  cn(
                    "group flex items-center gap-2.5 rounded-md px-2 py-1.5 text-sm text-sidebar-foreground transition-colors hover:bg-accent hover:text-accent-foreground",
                    isActive && "bg-accent font-medium text-foreground",
                  )
                }
              >
                <item.icon className="size-4 shrink-0 opacity-80" aria-hidden="true" />
                <span className="flex-1 truncate">{item.label}</span>
                {count > 0 && (
                  <span className="tabular rounded-full bg-primary/10 px-1.5 text-[11px] font-medium text-primary" aria-label={`${count} open`}>
                    {count}
                  </span>
                )}
              </NavLink>
            );
          })}
        </div>
      ))}
      <div className="mt-auto px-2 text-[11px] text-muted-foreground">v{status?.version ?? "—"}</div>
    </nav>
  );
}

export function Sidebar() {
  return (
    <aside className="sticky top-0 hidden h-dvh w-60 shrink-0 flex-col border-r bg-sidebar lg:flex">
      <div className="flex h-14 items-center border-b px-3">
        <Brand />
      </div>
      <SidebarNav />
    </aside>
  );
}
