import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import type { MockInstance } from "vitest";

import { ApiError } from "@/api/errors";
import { createMockApi, type LiveSyncScenario } from "@/api/mock";
import { qk } from "@/api/queries";
import { renderWithProviders } from "@/test/render";

import ImportPage from "./Import";

/** Jobs poll once a second; a 30 ms job is done by the second poll. */
const POLL = { timeout: 4000 };

async function setup(liveSync: LiveSyncScenario) {
  const api = createMockApi({ latencyMs: 0, jobDurationMs: 30, liveSync });
  const spies = {
    status: vi.spyOn(api, "liveSyncStatus"),
    sync: vi.spyOn(api, "startLiveSync"),
    probe: vi.spyOn(api, "startLiveSyncProbe"),
    imports: vi.spyOn(api, "listImports"),
    upload: vi.spyOn(api, "uploadImport"),
  };
  const user = userEvent.setup();
  renderWithProviders(<ImportPage />, { api, route: "/import" });
  await screen.findByTestId("live-sync-badge");
  return { api, user, ...spies };
}

const syncButton = () => screen.getByRole("button", { name: "Sync now" });
const probeButton = () => screen.getByRole("button", { name: "Check connection" });

describe("Import page: live sync", () => {
  it("explains how to enable it when it is off and unconfigured, with both actions disabled", async () => {
    await setup("off");
    expect(screen.getByTestId("live-sync-badge")).toHaveTextContent("Off");
    expect(screen.getByText("Live sync is off")).toBeInTheDocument();
    expect(screen.getByText(/To enable it, .*ORGANIZER_LIVE_SYNC_ENABLED=true/)).toBeInTheDocument();
    expect(syncButton()).toBeDisabled();
    expect(syncButton()).toHaveAttribute("aria-describedby", "sync-blocked");
    expect(probeButton()).toBeDisabled();
    expect(screen.getByText(/no connection to check/)).toBeInTheDocument();
    expect(screen.queryByTestId("probe-matrix")).not.toBeInTheDocument();
  });

  it("checks the connection while sync is off and shows the verification matrix", async () => {
    const { user, probe, status, sync } = await setup("off_configured");
    expect(syncButton()).toBeDisabled();
    expect(screen.getByText(/Check connection still works while it is off/)).toBeInTheDocument();
    await user.click(probeButton());
    expect(probe).toHaveBeenCalledWith("bearer_only");
    const matrix = await screen.findByTestId("probe-matrix", {}, POLL);
    const listRow = within(matrix).getByText("Conversation list").closest("tr") as HTMLElement;
    expect(listRow).toHaveTextContent("OK · HTTP 200");
    const projectRow = within(matrix).getByText("Project conversations").closest("tr") as HTMLElement;
    expect(projectRow).toHaveTextContent("Not attempted · no sample to check");
    expect(within(matrix).getByText("not checked")).toBeInTheDocument(); // session_context column
    expect(status.mock.calls.length).toBeGreaterThan(1);
    expect(sync).not.toHaveBeenCalled();
  });

  it("polls a sync job, then refreshes the live sync state and the import history", async () => {
    // Deterministic: the job's end is read by a refetch the test triggers, not by whichever 1 s poll tick comes first.
    const api = createMockApi({ latencyMs: 0, jobDurationMs: 30, liveSync: "never_run" });
    const status = vi.spyOn(api, "liveSyncStatus");
    const imports = vi.spyOn(api, "listImports");
    const user = userEvent.setup();
    const { queryClient } = renderWithProviders(<ImportPage />, { api, route: "/import" });
    expect(await screen.findByTestId("live-sync-badge")).toHaveTextContent("Never run");
    await waitFor(() => expect(imports).toHaveBeenCalledTimes(1));
    await user.click(syncButton());
    expect(await screen.findByTestId("live-sync-job")).toHaveTextContent("Live sync");
    await act(() => new Promise((r) => setTimeout(r, 60))); // past the 30 ms job
    // The status first: a read from mid-run would keep the job's own poll paused (the status carries the live step).
    // Then let its (setTimeout 0) notification render, so the job query is enabled again before it is refetched.
    await act(() => queryClient.refetchQueries({ queryKey: qk.liveSync }));
    await act(() => new Promise((r) => setTimeout(r, 0)));
    await act(() => queryClient.refetchQueries({ queryKey: qk.jobs }));
    expect(await screen.findByText("Finished", { exact: false, selector: "[data-testid=live-sync-job] span" })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("live-sync-badge")).toHaveTextContent("Partial"));
    expect(status.mock.calls.length).toBeGreaterThan(1);
    // The run's import row exists only in a history read after the job landed it, so its presence proves the
    // refresh. (Comparing call counts around the refetch raced the 1 s job poll on a cold, slow start.)
    expect(await screen.findByText("ChatGPT live sync", { selector: "td bdi" })).toBeInTheDocument();
    expect(imports.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText("Partial inventory")).toBeInTheDocument();
  });

  it("refreshes after a failed sync job and shows the token hint", async () => {
    const { user, status, imports } = await setup("token_expired");
    expect(screen.getByTestId("live-sync-issue")).toHaveTextContent(/Refresh the configured secret \(access token or session cookie\) on srv3 \(see DEPLOY\.md\)/);
    await waitFor(() => expect(imports).toHaveBeenCalledTimes(1));
    const calls = status.mock.calls.length;
    await user.click(syncButton());
    await waitFor(() => expect(screen.getByTestId("live-sync-job")).toHaveTextContent("Failed"), POLL);
    expect(screen.getByTestId("live-sync-job")).toHaveTextContent("ChatGPT rejected the credential (token_expired)");
    await waitFor(() => expect(status.mock.calls.length).toBeGreaterThan(calls));
    // a failed sync job may still have committed an import (pipeline_failed), so the inventory is refetched anyway
    await waitFor(() => expect(imports).toHaveBeenCalledTimes(2));
    expect(screen.getByTestId("live-sync-badge")).toHaveTextContent("Failed");
  });

  it("says a Cloudflare block cannot be retried from this host", async () => {
    await setup("blocked_cloudflare");
    const issue = screen.getByTestId("live-sync-issue");
    expect(issue).toHaveTextContent("Blocked by Cloudflare");
    expect(issue).toHaveTextContent(/cannot proceed from this host; use the export instead/);
    expect(issue).toHaveTextContent("HTTP 403");
  });

  it("disables both actions during a cooldown and says when to retry", async () => {
    await setup("rate_limited");
    expect(screen.getByTestId("live-sync-badge")).toHaveTextContent("Cooling down");
    expect(screen.getByTestId("live-sync-issue")).toHaveTextContent(/Retry after .+\(in 1\d minutes\)/);
    expect(syncButton()).toBeDisabled();
    expect(probeButton()).toBeDisabled();
    expect(syncButton()).toHaveAttribute("aria-describedby", "live-sync-cooldown");
    expect(document.getElementById("live-sync-cooldown")).toHaveTextContent(/Retry after/);
  });

  it("refreshes the state and shows the retry time when a sync is refused with 429", async () => {
    const { user, api, status } = await setup("never_run");
    vi.spyOn(api, "startLiveSync").mockRejectedValueOnce(new ApiError(429, "cooldown", { retryAfter: "600" }));
    const calls = status.mock.calls.length;
    await user.click(syncButton());
    expect(await screen.findByText("ChatGPT asked for a cooldown")).toBeInTheDocument();
    expect(screen.getByText(/Retry after .+\(in 10 minutes\)/)).toBeInTheDocument();
    await waitFor(() => expect(status.mock.calls.length).toBeGreaterThan(calls));
  });

  it("explains a partial inventory and compares both auth modes", async () => {
    await setup("partial");
    expect(screen.getByTestId("live-sync-badge")).toHaveTextContent("Partial");
    expect(screen.getByText("Partial inventory")).toBeInTheDocument();
    expect(screen.getByText(/archived list unverified.*nothing is marked missing, moved or deleted/)).toBeInTheDocument();
    expect(screen.queryByTestId("live-sync-issue")).not.toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Auth mode to check" })).toBeInTheDocument();
    const matrix = screen.getByTestId("probe-matrix");
    expect(within(matrix).getAllByRole("columnheader").map((h) => h.textContent)).toEqual([
      "Check",
      expect.stringContaining("Bearer only"),
      expect.stringContaining("Session context"),
    ]);
  });
});

describe("Import page: live sync progress", () => {
  // Only Date is faked, to step the mock's clock; status re-reads are triggered by hand instead of waiting for polls.
  const t0 = Date.parse("2026-12-03T10:00:00Z");
  // Sonner's store is global, so earlier tests' toasts can still be on screen: watch the calls instead.
  let toasts: Record<"success" | "warning" | "error" | "info", MockInstance>;
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(t0);
    toasts = { success: vi.spyOn(toast, "success"), warning: vi.spyOn(toast, "warning"), error: vi.spyOn(toast, "error"), info: vi.spyOn(toast, "info") };
  });
  afterEach(() => {
    vi.useRealTimers();
    for (const spy of Object.values(toasts)) spy.mockRestore();
  });

  async function setupAt(liveSync: LiveSyncScenario, jobDurationMs = 10_000) {
    const api = createMockApi({ latencyMs: 0, jobDurationMs, liveSync });
    const user = userEvent.setup();
    const ctx = renderWithProviders(<ImportPage />, { api, route: "/import" });
    await screen.findByTestId("live-sync-badge");
    /** Step the mock's clock and re-read the status, then let the query's (setTimeout 0) notification render. */
    const reread = async (ms: number) => {
      vi.setSystemTime(t0 + ms);
      await act(() => ctx.queryClient.refetchQueries({ queryKey: qk.liveSync }));
      await act(() => new Promise((r) => setTimeout(r, 0)));
    };
    return { api, user, reread, queryClient: ctx.queryClient };
  }

  it("shows a scheduled sync it did not start, disables both actions, and does not toast when it ends", async () => {
    // A 10 s `sync` job queued 2 s ago: its live step runs from -0.5 s to 5 s, the job ends at 8 s.
    const { reread } = await setupAt("running_scheduled");
    const line = await screen.findByTestId("live-sync-run");
    expect(line).toHaveTextContent("Scheduled sync");
    expect(line).toHaveTextContent("Listing conversations");
    // The interval comes from /api/status (the mock's sync.interval_minutes), not a hard-coded "hourly".
    await waitFor(() => expect(line).toHaveTextContent("Started by the schedule (every 60 min)"));
    expect(line).toHaveTextContent(/appear in Organizer as each batch is imported, with a provisional classification soon after/);
    const bar = within(line).getByRole("progressbar");
    expect(bar).toHaveAttribute("data-state", "indeterminate");
    expect(bar).not.toHaveAttribute("aria-valuenow");
    expect(bar).toHaveAttribute("aria-valuetext", "Listing conversations");
    // Still under reduced motion: a static striped fill, not a dim bar that reads as nearly done.
    expect(bar.firstElementChild).toHaveClass("motion-reduce:animate-none", "motion-reduce:w-full", "motion-reduce:bg-progress-stripes");
    expect(syncButton()).toBeDisabled();
    expect(probeButton()).toBeDisabled();
    expect(syncButton()).toHaveAttribute("aria-describedby", "live-sync-running");
    expect(screen.getByText("Previous attempt")).toBeInTheDocument();
    expect(screen.getByTestId("live-sync-badge")).toHaveTextContent("Running");
    expect(screen.queryByTestId("live-sync-job")).not.toBeInTheDocument();
    // One polite region for the card, mounted before the run line and kept after it goes.
    const announcer = screen.getByTestId("live-sync-announcer");
    expect(announcer).toHaveAttribute("aria-live", "polite");
    expect(announcer).toHaveTextContent("Scheduled sync: listing conversations.");
    expect(line.querySelector("[aria-live]")).toBeNull();

    await reread(2300); // live fraction 0.5: 3 of 8 fetched, first batch committed and previewed
    await waitFor(() => expect(screen.getByTestId("live-sync-counts")).toHaveTextContent("3 of 8 details fetched · 3 imported · 3 classified"));
    expect(screen.queryByTestId("live-sync-next-run")).not.toBeInTheDocument(); // the checkpoint's backlog is stale mid-run
    const fetching = within(screen.getByTestId("live-sync-run")).getByRole("progressbar");
    expect(fetching).toHaveAttribute("data-state", "loading");
    expect(fetching).toHaveAttribute("aria-valuenow", "37.5");
    expect(fetching).toHaveAttribute("aria-valuetext", "3 of 8 details fetched");
    expect(screen.getByTestId("live-sync-run")).toHaveTextContent("38% of details");
    expect(announcer).toHaveTextContent("Scheduled sync: reading from chatgpt. 3 conversations imported so far.");

    await reread(8001);
    await waitFor(() => expect(screen.queryByTestId("live-sync-run")).not.toBeInTheDocument());
    expect(screen.queryByText("Previous attempt")).not.toBeInTheDocument();
    expect(within(screen.getByTestId("live-sync-last-run")).getByText("Imported").nextSibling).toHaveTextContent("8");
    expect(syncButton()).toBeEnabled();
    expect(screen.getByTestId("live-sync-announcer")).toBe(announcer);
    expect(announcer).toHaveTextContent("Scheduled sync finished. 8 conversations imported.");
    for (const t of Object.values(toasts)) expect(t).not.toHaveBeenCalled();
  });

  it("labels the run's own fresh summary as the last attempt while its pipeline runs, and does not poll the job during its live step", async () => {
    // The seeded summary is from 50 minutes ago; Sync now's 10 s job has its live step 1–6.5 s, then the pipeline.
    const { user, reread, queryClient } = await setupAt("succeeded");
    await user.click(syncButton());
    await waitFor(() => expect(toasts.info).toHaveBeenCalled());
    await reread(500); // queued, no `running` yet: the summary on screen is the previous one
    expect(screen.getByText("Previous attempt")).toBeInTheDocument();
    expect(screen.getByTestId("live-sync-announcer")).toHaveTextContent(/^Live sync: (waiting|listing conversations)\./);

    await reread(3500);
    await waitFor(() => expect(screen.getByTestId("live-sync-counts")).toHaveTextContent("3 imported"));
    expect(screen.getByText("Previous attempt")).toBeInTheDocument();
    const jobQuery = queryClient.getQueryCache().findAll({ queryKey: ["jobs"] }).find((q) => q.queryKey.length === 2 && q.queryKey[1]);
    expect(jobQuery?.isDisabled()).toBe(true); // the status carries this step

    await reread(7000); // the live step finalized this run; its job is in `analyze`
    await act(() => queryClient.refetchQueries({ queryKey: qk.jobs }));
    await waitFor(() => expect(screen.getByTestId("live-sync-job")).toHaveTextContent("Analysing conversations"));
    expect(jobQuery?.isDisabled()).toBe(false);
    expect(screen.queryByText("Previous attempt")).not.toBeInTheDocument();
    const lastRun = screen.getByTestId("live-sync-last-run");
    expect(within(lastRun).getByText("Last attempt")).toBeInTheDocument();
    expect(within(lastRun).getByText("Imported").nextSibling).toHaveTextContent("8");
    expect(screen.getByTestId("live-sync-announcer")).toHaveTextContent("Live sync: analysing conversations.");
  });

  it("shows its own run's batches in a single line, then the pipeline, then a toast with the imported count", async () => {
    const { user, reread, queryClient } = await setupAt("never_run");
    await user.click(syncButton());
    await waitFor(() => expect(toasts.info).toHaveBeenCalledWith("Live sync started", { description: expect.stringMatching(/as each batch is imported/) }));
    await reread(3500); // first batch committed
    await waitFor(() => expect(screen.getByTestId("live-sync-counts")).toHaveTextContent("3 of 8 details fetched · 3 imported"));
    expect(screen.getAllByTestId("live-sync-job")).toHaveLength(1);
    expect(screen.getByTestId("live-sync-job")).toHaveTextContent("Live sync");
    expect(screen.queryByTestId("live-sync-run")).not.toBeInTheDocument();
    expect(syncButton()).toBeDisabled();

    await reread(7000); // live step over: the job's pipeline line takes over
    await act(() => queryClient.refetchQueries({ queryKey: qk.jobs }));
    await waitFor(() => expect(screen.getByTestId("live-sync-job")).toHaveTextContent("Analysing conversations"));
    expect(screen.queryByTestId("live-sync-counts")).not.toBeInTheDocument();
    expect(screen.queryByText("Previous attempt")).not.toBeInTheDocument(); // the summary on screen is this run's

    vi.setSystemTime(t0 + 10_001);
    await act(() => queryClient.refetchQueries({ queryKey: qk.jobs }));
    await waitFor(() =>
      expect(toasts.warning).toHaveBeenCalledWith("Live sync finished with gaps", { description: expect.stringMatching(/8 read in full, 8 imported\./) }),
    );
  });

  it("shows a known empty detail queue as done, without NaN", async () => {
    const { api, reread } = await setupAt("never_run");
    const real = await api.liveSyncStatus();
    vi.spyOn(api, "liveSyncStatus").mockResolvedValue({
      ...real,
      running: {
        run_id: "live-x", job_id: null, job_kind: null, started_at: new Date(t0).toISOString(), updated_at: new Date(t0).toISOString(),
        stage: "import", conversations_seen: 21, details_total: 0, details_fetched: 0, conversations_imported: 0, batches_committed: 1,
        requests: 9, import_id: "imp-9",
      },
    });
    await reread(0);
    const line = await screen.findByTestId("live-sync-run");
    expect(line).toHaveTextContent("Command-line sync");
    expect(line).toHaveTextContent("No details to fetch · 0 imported");
    expect(line).toHaveTextContent("100%");
    expect(line).not.toHaveTextContent(/NaN/);
    expect(within(line).getByRole("progressbar")).toHaveAttribute("aria-valuenow", "100");
  });

  it("keeps the run line and the disabled actions when a background status refetch fails", async () => {
    const { api, reread } = await setupAt("running_cli");
    expect(await screen.findByTestId("live-sync-run")).toHaveTextContent("Command-line sync");
    vi.spyOn(api, "liveSyncStatus").mockRejectedValue(new ApiError(0, "Network error"));
    await reread(3000);
    expect(await screen.findByText(/Cannot reach the server/)).toBeInTheDocument();
    expect(screen.getByTestId("live-sync-run")).toHaveTextContent("Command-line sync");
    expect(syncButton()).toBeDisabled();
  });
});

describe("Import page: live sync outcomes and older servers", () => {
  it("shows no kept line when a partial stop kept nothing", async () => {
    const api = createMockApi({ latencyMs: 0, liveSync: "rate_limited_partial" });
    const real = await api.liveSyncStatus();
    vi.spyOn(api, "liveSyncStatus").mockResolvedValue({ ...real, last_run: { ...(real.last_run as NonNullable<typeof real.last_run>), conversations_imported: 0 } });
    renderWithProviders(<ImportPage />, { api, route: "/import" });
    expect(await screen.findByTestId("live-sync-issue")).toHaveTextContent("Rate limited");
    expect(screen.queryByTestId("live-sync-kept")).not.toBeInTheDocument();
  });

  it("shows a partial stop with its hint and the count that landed", async () => {
    await setup("rate_limited_partial");
    expect(screen.getByTestId("live-sync-badge")).toHaveTextContent("Cooling down");
    const issue = screen.getByTestId("live-sync-issue");
    expect(issue).toHaveTextContent("Rate limited");
    expect(issue).toHaveTextContent(/Retry after/);
    expect(screen.getByTestId("live-sync-kept")).toHaveTextContent("4 conversations imported before the run stopped were kept.");
    expect(within(screen.getByTestId("live-sync-last-run")).getByText("Imported").nextSibling).toHaveTextContent("4");
    expect(screen.getByText("Partial inventory")).toBeInTheDocument();
  });

  it("shows an unknown imported count as a dash for summaries from older servers", async () => {
    const api = createMockApi({ latencyMs: 0, liveSync: "partial" });
    const real = await api.liveSyncStatus();
    const { conversations_imported: _drop, ...oldRun } = real.last_run as NonNullable<typeof real.last_run>;
    vi.spyOn(api, "liveSyncStatus").mockResolvedValue({ ...real, last_run: oldRun });
    renderWithProviders(<ImportPage />, { api, route: "/import" });
    const lastRun = await screen.findByTestId("live-sync-last-run");
    expect(within(lastRun).getByText("Imported").nextSibling).toHaveTextContent("—");
    expect(screen.getByText("Partial inventory")).toBeInTheDocument();
  });

  // "14:05" today, "4 Dec, 14:05" when the run falls on another day.
  const clock = /(?:\d{1,2} [A-Z][a-z]{2}, )?\d{2}:\d{2}/.source;

  it("names the catch-up run after a rate-limited partial stop, next to the cooldown it waits for", async () => {
    await setup("rate_limited_partial");
    const next = screen.getByTestId("live-sync-next-run");
    expect(next).toHaveTextContent(new RegExp(`^Catch-up run at ${clock} · 42 left$`));
    expect(next).toHaveAttribute("title", expect.stringMatching(/2026|\d{4}/));
    expect(screen.getByTestId("live-sync-issue")).toHaveTextContent(/ChatGPT asked for a cooldown\. Retry after/);
  });

  it("tells an unknown backlog from a known empty one", async () => {
    await setup("rate_limited"); // the listing failed: the backlog is unknown
    expect(screen.getByTestId("live-sync-next-run")).toHaveTextContent(new RegExp(`^Catch-up run at ${clock} · backlog unknown$`));
  });

  it("shows the next scheduled run with nothing left after a run that read everything", async () => {
    await setup("succeeded");
    expect(screen.getByTestId("live-sync-next-run")).toHaveTextContent(new RegExp(`^Next scheduled run at ${clock} · nothing left$`));
  });

  it("keeps the pause text and shows a known backlog when no automatic run is due", async () => {
    const api = createMockApi({ latencyMs: 0, liveSync: "rate_limited_partial" });
    const real = await api.liveSyncStatus();
    vi.spyOn(api, "liveSyncStatus").mockResolvedValue({ ...real, retry_at: null, paused: true, next_run: null, backlog: 42 });
    renderWithProviders(<ImportPage />, { api, route: "/import" });
    expect(await screen.findByTestId("live-sync-paused")).toHaveTextContent(/Scheduled runs are paused/);
    expect(screen.getByTestId("live-sync-next-run")).toHaveTextContent("42 conversations left to read.");
  });

  it("shows no backlog while live sync is off", async () => {
    const api = createMockApi({ latencyMs: 0, liveSync: "rate_limited_partial" });
    const real = await api.liveSyncStatus();
    vi.spyOn(api, "liveSyncStatus").mockResolvedValue({ ...real, enabled: false, retry_at: null, next_run: null, backlog: 42 });
    renderWithProviders(<ImportPage />, { api, route: "/import" });
    expect(await screen.findByTestId("live-sync-badge")).toHaveTextContent("Off");
    expect(screen.queryByTestId("live-sync-next-run")).not.toBeInTheDocument();
  });

  it("shows no classified count, next run or backlog, and the old batch note, for older servers", async () => {
    const api = createMockApi({ latencyMs: 0, liveSync: "running_cli" });
    const real = api.liveSyncStatus.bind(api);
    vi.spyOn(api, "liveSyncStatus").mockImplementation(async () => {
      const { next_run: _n, backlog: _b, classification_revision: _r, running, ...older } = await real();
      if (!running) return older;
      const { conversations_classified: _c, ...olderRun } = running;
      return { ...older, running: olderRun };
    });
    renderWithProviders(<ImportPage />, { api, route: "/import" });
    const line = await screen.findByTestId("live-sync-run");
    expect(line).toHaveTextContent(/analysis runs once, after the last batch/);
    expect(line).not.toHaveTextContent(/classified|provisional/);
    expect(screen.queryByTestId("live-sync-next-run")).not.toBeInTheDocument();
  });

  it("falls back to the job line when the server sends no `running`", async () => {
    const api = createMockApi({ latencyMs: 0, jobDurationMs: 30, liveSync: "never_run" });
    const real = api.liveSyncStatus.bind(api);
    vi.spyOn(api, "liveSyncStatus").mockImplementation(async () => {
      const { running: _r, ...older } = await real();
      return older;
    });
    const user = userEvent.setup();
    renderWithProviders(<ImportPage />, { api, route: "/import" });
    await screen.findByTestId("live-sync-badge");
    await user.click(syncButton());
    expect(await screen.findByTestId("live-sync-job")).toHaveTextContent("Live sync");
    await waitFor(() => expect(screen.getByTestId("live-sync-badge")).toHaveTextContent("Partial"), POLL);
    expect(screen.queryByTestId("live-sync-run")).not.toBeInTheDocument();
    expect(syncButton()).toBeEnabled();
  });
});

describe("Import page: export upload", () => {
  it("still uploads an export without any live sync credential", async () => {
    const { user, upload, sync } = await setup("off");
    expect(screen.getByText(/The official export needs no account credential/)).toBeInTheDocument();
    expect(screen.getByText(/Live sync \(below\) is optional/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "I have the zip" }));
    await user.upload(screen.getByLabelText("Export file"), new File(["{}"], "chatgpt-export.zip", { type: "application/zip" }));
    await user.click(screen.getByRole("button", { name: /Upload and import/ }));
    await waitFor(() => expect(upload).toHaveBeenCalledTimes(1));
    expect(upload.mock.calls[0]?.[0].name).toBe("chatgpt-export.zip");
    expect(await screen.findByText("3 · Processing")).toBeInTheDocument();
    expect(sync).not.toHaveBeenCalled();
  });
});
