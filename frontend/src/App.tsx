import { type QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { lazy, type ReactNode, Suspense } from "react";
import { BrowserRouter, MemoryRouter, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { Toaster } from "sonner";

import type { Api } from "@/api/api";
import { ApiProvider, useApi } from "@/api/context";
import { isApiError } from "@/api/errors";
import { qk } from "@/api/queries";
import { AppShell } from "@/components/layout/AppShell";
import { ErrorState } from "@/components/states";
import { Skeleton } from "@/components/ui/skeleton";
import { TooltipProvider } from "@/components/ui/tooltip";
import { ThemeProvider, useTheme } from "@/lib/theme";
import { ROUTER_FUTURE } from "@/lib/router";
import { userName } from "@/lib/user";
import LoginPage from "@/pages/Login";

const OverviewPage = lazy(() => import("@/pages/Overview"));
const ImportPage = lazy(() => import("@/pages/Import"));
const ProjectsPage = lazy(() => import("@/pages/Projects"));
const ProjectDetailPage = lazy(() => import("@/pages/ProjectDetail"));
const ConversationsPage = lazy(() => import("@/pages/Conversations"));
const ConversationDetailPage = lazy(() => import("@/pages/ConversationDetail"));
const ReviewPage = lazy(() => import("@/pages/Review"));
const NamesPage = lazy(() => import("@/pages/Names"));
const OverlapsPage = lazy(() => import("@/pages/Overlaps"));
const PlanPage = lazy(() => import("@/pages/Plan"));
const HistoryPage = lazy(() => import("@/pages/History"));
const CalibrationPage = lazy(() => import("@/pages/Calibration"));
const SettingsPage = lazy(() => import("@/pages/Settings"));
const NotFoundPage = lazy(() => import("@/pages/NotFound"));

function PageFallback() {
  return (
    <div className="space-y-4" aria-busy="true" aria-label="Loading page">
      <Skeleton className="h-8 w-56" />
      <Skeleton className="h-4 w-96 max-w-full" />
      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        {Array.from({ length: 4 }, (_, i) => (
          <Skeleton key={i} className="h-24 rounded-xl" />
        ))}
      </div>
      <Skeleton className="h-72 rounded-xl" />
    </div>
  );
}

/** Gate for every page except /login: checks the session with /api/auth/me. */
function RequireAuth({ children }: { children: (user: string) => ReactNode }) {
  const api = useApi();
  const location = useLocation();
  const me = useQuery({ queryKey: qk.me, queryFn: () => api.me(), retry: false, staleTime: 5 * 60_000 });
  if (me.isPending) {
    return (
      <div className="flex min-h-dvh items-center justify-center" aria-busy="true">
        <Skeleton className="h-10 w-40" />
      </div>
    );
  }
  if (me.isError) {
    if (isApiError(me.error) && me.error.status === 401) {
      const next = location.pathname + location.search;
      return <Navigate to={`/login${next && next !== "/" ? `?next=${encodeURIComponent(next)}` : ""}`} replace />;
    }
    return (
      <div className="mx-auto max-w-lg p-6 pt-24">
        <ErrorState error={me.error} onRetry={() => void me.refetch()} />
      </div>
    );
  }
  return <>{children(userName(me.data))}</>;
}

export function AppRoutes() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route
        element={
          <RequireAuth>
            {(user) => <AppShell user={user} />}
          </RequireAuth>
        }
      >
        <Route index element={<Lazy><OverviewPage /></Lazy>} />
        <Route path="import" element={<Lazy><ImportPage /></Lazy>} />
        <Route path="projects" element={<Lazy><ProjectsPage /></Lazy>} />
        <Route path="projects/:id" element={<Lazy><ProjectDetailPage /></Lazy>} />
        <Route path="conversations" element={<Lazy><ConversationsPage /></Lazy>} />
        <Route path="conversations/:id" element={<Lazy><ConversationDetailPage /></Lazy>} />
        <Route path="review" element={<Lazy><ReviewPage /></Lazy>} />
        <Route path="names" element={<Lazy><NamesPage /></Lazy>} />
        <Route path="overlaps" element={<Lazy><OverlapsPage /></Lazy>} />
        <Route path="plan" element={<Lazy><PlanPage /></Lazy>} />
        <Route path="history" element={<Lazy><HistoryPage /></Lazy>} />
        <Route path="calibration" element={<Lazy><CalibrationPage /></Lazy>} />
        <Route path="settings" element={<Lazy><SettingsPage /></Lazy>} />
        <Route path="*" element={<Lazy><NotFoundPage /></Lazy>} />
      </Route>
    </Routes>
  );
}

function Lazy({ children }: { children: ReactNode }) {
  return <Suspense fallback={<PageFallback />}>{children}</Suspense>;
}

function ThemedToaster() {
  const { resolved } = useTheme();
  return <Toaster theme={resolved} richColors closeButton position="bottom-right" />;
}

/** Providers shared by the app and the tests. */
export function AppProviders({ api, queryClient, children }: { api: Api; queryClient: QueryClient; children: ReactNode }) {
  return (
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <ApiProvider api={api}>
          <TooltipProvider delayDuration={300}>
            {children}
            <ThemedToaster />
          </TooltipProvider>
        </ApiProvider>
      </QueryClientProvider>
    </ThemeProvider>
  );
}

export function App({ api, queryClient, initialPath }: { api: Api; queryClient: QueryClient; initialPath?: string }) {
  return (
    <AppProviders api={api} queryClient={queryClient}>
      {initialPath ? (
        <MemoryRouter initialEntries={[initialPath]} future={ROUTER_FUTURE}>
          <AppRoutes />
        </MemoryRouter>
      ) : (
        <BrowserRouter future={ROUTER_FUTURE}>
          <AppRoutes />
        </BrowserRouter>
      )}
    </AppProviders>
  );
}
