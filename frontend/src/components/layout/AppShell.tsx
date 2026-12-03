import { useQueryClient } from "@tanstack/react-query";
import { LogOut, Menu, UserRound } from "lucide-react";
import { useEffect, useState } from "react";
import { Outlet, useLocation, useNavigate } from "react-router-dom";

import { useApi } from "@/api/context";
import { LiveSyncPollProvider, useLiveSyncWatch } from "@/api/queries";
import { Button } from "@/components/ui/button";
import { Dialog, DialogDescription, DialogTitle, SheetContent } from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";

import { ModeBadge, ModeBanner } from "./ModeBanner";
import { SearchCommand } from "./SearchCommand";
import { Brand, Sidebar, SidebarNav } from "./Sidebar";
import { ThemeToggle } from "./ThemeToggle";

function UserMenu({ user }: { user: string }) {
  const api = useApi();
  const qc = useQueryClient();
  const navigate = useNavigate();
  const logout = async () => {
    try {
      await api.logout();
    } finally {
      qc.clear();
      navigate("/login", { replace: true });
    }
  };
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="ghost" size="icon-sm" aria-label="Account">
          <UserRound />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuLabel>
          Signed in as <bdi className="font-semibold text-foreground">{user}</bdi>
        </DropdownMenuLabel>
        <DropdownMenuSeparator />
        <DropdownMenuItem onSelect={() => void logout()}>
          <LogOut /> Sign out
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** Live sync batches land while any page is open, so the shell (not the Import page) watches the run. A leaf, so each poll re-renders nothing else. */
function LiveSyncWatcher() {
  useLiveSyncWatch();
  return null;
}

export function AppShell({ user }: { user: string }) {
  const [mobileOpen, setMobileOpen] = useState(false);
  const location = useLocation();
  useEffect(() => setMobileOpen(false), [location.pathname]);

  return (
    <>
      {/* Outside the provider: the watcher is the one poller everything below reads from. */}
      <LiveSyncWatcher />
      <LiveSyncPollProvider value={true}>
        <div className="flex min-h-dvh">
          <a
            href="#main"
            className="sr-only z-50 rounded-md bg-primary px-3 py-2 text-primary-foreground focus:not-sr-only focus:fixed focus:left-2 focus:top-2"
          >
            Skip to content
          </a>
          <Sidebar />
          <Dialog open={mobileOpen} onOpenChange={setMobileOpen}>
            <SheetContent aria-describedby={undefined}>
              <DialogTitle className="sr-only">Navigation</DialogTitle>
              <DialogDescription className="sr-only">Pages of the organizer</DialogDescription>
              <div className="flex h-14 items-center border-b px-3">
                <Brand />
              </div>
              <SidebarNav onNavigate={() => setMobileOpen(false)} />
            </SheetContent>
          </Dialog>
          <div className="flex min-w-0 flex-1 flex-col">
            <header className="sticky top-0 z-30 bg-background/85 backdrop-blur supports-[backdrop-filter]:bg-background/70">
              <div className="flex h-14 items-center gap-2 border-b px-3 sm:gap-3 sm:px-6">
                <Button variant="ghost" size="icon-sm" className="lg:hidden" aria-label="Open navigation" onClick={() => setMobileOpen(true)}>
                  <Menu />
                </Button>
                <div className="min-w-0 flex-1">
                  <SearchCommand />
                </div>
                <ModeBadge />
                <ThemeToggle />
                <UserMenu user={user} />
              </div>
              <ModeBanner />
            </header>
            <main id="main" className="mx-auto w-full max-w-[1400px] flex-1 px-4 py-6 sm:px-6 lg:py-8">
              <Outlet />
            </main>
          </div>
        </div>
      </LiveSyncPollProvider>
    </>
  );
}
