import type { Api } from "./api";
import { createHttpApi } from "./client";

export type { Api } from "./api";
export { ApiError, errorMessage, isApiError } from "./errors";

/** True when the app runs against the in-memory mock (VITE_MOCK=1). Constant-folded at build time. */
export const MOCK_MODE = import.meta.env.VITE_MOCK === "1" || import.meta.env.VITE_MOCK === "true";

/** The API for this build. The mock (and its synthetic data) is only bundled when VITE_MOCK=1. */
export async function createAppApi(): Promise<Api> {
  if (MOCK_MODE) {
    const { createMockApi, LIVE_SYNC_SCENARIOS } = await import("./mock");
    // `?mock_live_sync=token_expired` (etc.) previews the other live sync states.
    const wanted = new URLSearchParams(window.location.search).get("mock_live_sync");
    return createMockApi({ latencyMs: 250, liveSync: LIVE_SYNC_SCENARIOS.find((s) => s === wanted) });
  }
  return createHttpApi();
}
