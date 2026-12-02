/**
 * Test helpers: render with every app provider around the in-memory mock API (synthetic data).
 */
import { type QueryClient } from "@tanstack/react-query";
import { render, type RenderResult } from "@testing-library/react";
import type { ReactElement } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import type { Api } from "@/api/api";
import { createMockApi, type MockOptions } from "@/api/mock";
import { App, AppProviders } from "@/App";
import { createQueryClient } from "@/lib/queryClient";
import { ROUTER_FUTURE } from "@/lib/router";

export interface TestContext {
  api: Api;
  queryClient: QueryClient;
}

function makeContext(opts: { api?: Api; mock?: MockOptions } = {}): TestContext {
  const queryClient = createQueryClient();
  queryClient.setDefaultOptions({ queries: { retry: false, staleTime: Infinity, refetchOnWindowFocus: false }, mutations: { retry: false } });
  return { api: opts.api ?? createMockApi({ latencyMs: 0, ...opts.mock }), queryClient };
}

/** Render a single element (e.g. a page) at `route`, matched by `path`. */
export function renderWithProviders(
  ui: ReactElement,
  opts: { api?: Api; mock?: MockOptions; route?: string; path?: string } = {},
): RenderResult & TestContext {
  const ctx = makeContext(opts);
  const result = render(
    <AppProviders api={ctx.api} queryClient={ctx.queryClient}>
      <MemoryRouter initialEntries={[opts.route ?? "/"]} future={ROUTER_FUTURE}>
        <Routes>
          <Route path={opts.path ?? "*"} element={ui} />
          <Route path="/login" element={<p>login page</p>} />
        </Routes>
      </MemoryRouter>
    </AppProviders>,
  );
  return { ...result, ...ctx };
}

/** Render the whole app (routing, auth gate, shell) at `path`. */
export function renderApp(path: string, opts: { api?: Api; mock?: MockOptions } = {}): RenderResult & TestContext {
  const ctx = makeContext(opts);
  const result = render(<App api={ctx.api} queryClient={ctx.queryClient} initialPath={path} />);
  return { ...result, ...ctx };
}
