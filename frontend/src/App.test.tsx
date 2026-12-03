import type { QueryClient } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { ApiError } from "@/api/errors";
import { createMockApi } from "@/api/mock";
import { qk } from "@/api/queries";
import type { LiveSyncProgress, LiveSyncStatus, RunSummary } from "@/api/types";
import { renderApp } from "@/test/render";

describe("auth", () => {
  it("redirects to /login when the session is missing (401)", async () => {
    renderApp("/review", { mock: { loggedIn: false } });
    expect(await screen.findByRole("heading", { name: "ChatGPT Organizer" })).toBeInTheDocument();
    expect(screen.getByLabelText("Username")).toBeInTheDocument();
  });

  it("shows an error for wrong credentials and signs in otherwise", async () => {
    const user = userEvent.setup();
    renderApp("/", { mock: { loggedIn: false } });
    await user.type(await screen.findByLabelText("Username"), "admin");
    await user.type(screen.getByLabelText("Password"), "wrong");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Wrong username or password.");

    await user.clear(screen.getByLabelText("Password"));
    await user.type(screen.getByLabelText("Password"), "correct horse");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    // The Overview page is lazy-loaded; under a parallel test run its first import can take over a second.
    expect(await screen.findByRole("heading", { name: "Overview" }, { timeout: 5000 })).toBeInTheDocument();
  }, 15_000); // above the inner 5 s wait, which the default 5 s test timeout would cut short

  it("shows a retryable error (not the login page) when the backend is down", async () => {
    const api = createMockApi();
    vi.spyOn(api, "me").mockRejectedValue(new ApiError(0, "Network error"));
    renderApp("/", { api });
    expect(await screen.findByRole("alert")).toHaveTextContent(/Cannot reach the server/);
  });
});

describe("overview", () => {
  it("shows real counts from /api/stats and the dry-run banner", async () => {
    const api = createMockApi();
    const stats = await api.stats();
    renderApp("/", { api });
    expect(await screen.findByRole("heading", { name: "Overview" })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("stat-Conversations")).toHaveTextContent(String(stats.conversations_total)));
    expect(screen.getByTestId("stat-Projects")).toHaveTextContent(String(stats.projects_total));
    expect(screen.getByTestId("stat-Review queue")).toHaveTextContent(String(stats.review_open));
    expect(await screen.findByText(/Dry run — nothing is changed in ChatGPT; apply the checklist manually/)).toBeInTheDocument();
    expect(screen.getByTestId("mode-badge")).toHaveTextContent("Dry run");
    expect(screen.getByText("Offline heuristic mode", { selector: "p" })).toBeInTheDocument();
  });

  it("shows live sync in the system status panel, linking to the Import page", async () => {
    renderApp("/", { mock: { liveSync: "token_expired" } });
    const title = await screen.findByText("Live sync", { selector: "p" });
    const row = title.closest("div.flex.gap-3") as HTMLElement;
    expect(within(row).getByText("Failed")).toBeInTheDocument();
    expect(within(row).getByText(/Token expired: ChatGPT rejected the credential/)).toBeInTheDocument();
    expect(within(row).getByRole("link", { name: "Open live sync" })).toHaveAttribute("href", "/import");
  });

  it("marks a scheduler run that is a catch-up, and only that one", async () => {
    renderApp("/", { mock: { liveSync: "rate_limited_partial" } });
    const title = await screen.findByText("Scheduler", { selector: "p" });
    const row = title.closest("div.flex.gap-3") as HTMLElement;
    expect(within(row).getByText(/^Next run .+ \(catch-up\)$/)).toBeInTheDocument();
  });

  it("shows no catch-up mark for the regular interval", async () => {
    renderApp("/", { mock: { liveSync: "succeeded" } });
    const title = await screen.findByText("Scheduler", { selector: "p" });
    const row = title.closest("div.flex.gap-3") as HTMLElement;
    expect(within(row).getByText(/^Next run /)).not.toHaveTextContent("catch-up");
  });

  it("renders unknown counts as an em dash, never a placeholder number", async () => {
    const api = createMockApi();
    const real = await api.stats();
    vi.spyOn(api, "stats").mockResolvedValue({ ...real, review_open: undefined as unknown as number });
    renderApp("/", { api });
    await waitFor(() => expect(screen.getByTestId("stat-Review queue")).toHaveTextContent("—"));
  });

  it("marks live mode in red", async () => {
    renderApp("/", { mock: { mode: "live", llmConfigured: true } });
    const badge = await screen.findByTestId("mode-badge");
    expect(badge).toHaveTextContent("LIVE");
    expect(screen.getByText(/LIVE — eligible operations/)).toBeInTheDocument();
    expect(screen.queryByText("Offline heuristic mode", { selector: "p" })).not.toBeInTheDocument();
  });
});

describe("live sync, away from the Import page", () => {
  afterEach(() => vi.useRealTimers());

  /** Re-read the status, then let the query's (setTimeout 0) notification render and run the shell's effects. */
  const reread = async (queryClient: QueryClient) => {
    await act(() => queryClient.refetchQueries({ queryKey: qk.liveSync }));
    await act(() => new Promise((r) => setTimeout(r, 0)));
  };

  const progress = (over: Partial<LiveSyncProgress>): LiveSyncProgress => ({
    run_id: "live-ext",
    job_id: "job-ext",
    job_kind: "sync",
    started_at: "2026-12-03T10:00:00Z",
    updated_at: "2026-12-03T10:00:05Z",
    stage: "fetch",
    conversations_seen: 30,
    details_total: 8,
    details_fetched: 2,
    conversations_imported: 0,
    batches_committed: 0,
    requests: 11,
    import_id: null,
    ...over,
  });
  const keyCalls = (spy: { mock: { calls: unknown[][] } }, key: readonly unknown[]) =>
    spy.mock.calls.filter(([f]) => JSON.stringify((f as { queryKey?: unknown } | undefined)?.queryKey) === JSON.stringify(key)).length;

  it("refreshes the inventory once per committed batch, never on heartbeats, and analysis when the run's job ends (failed too)", async () => {
    const api = createMockApi({ liveSync: "never_run" });
    const base = await api.liveSyncStatus();
    let current: LiveSyncStatus = { ...base, running: progress({}) };
    vi.spyOn(api, "liveSyncStatus").mockImplementation(async () => structuredClone(current));
    const getJob = vi.spyOn(api, "getJob").mockResolvedValue({
      id: "job-ext", kind: "sync", status: "failed", stage: "analyze", progress: 0.8, message: null, created_at: "2026-12-03T10:00:00Z",
      started_at: "2026-12-03T10:00:00Z", finished_at: "2026-12-03T10:02:00Z", error: "Pipeline failed", result: null,
    });
    const { queryClient } = renderApp("/conversations", { api });
    expect(await screen.findByRole("heading", { name: "Conversations" })).toBeInTheDocument();
    const inv = vi.spyOn(queryClient, "invalidateQueries");
    const step = async (next: LiveSyncStatus) => {
      current = next;
      await reread(queryClient);
    };
    const batches = () => keyCalls(inv, ["conversations"]);

    await step({ ...current, running: progress({ batches_committed: 1, conversations_imported: 3, details_fetched: 3, import_id: "imp-9" }) });
    expect(batches()).toBe(1);
    expect(keyCalls(inv, qk.stats)).toBe(1);
    expect(keyCalls(inv, qk.imports)).toBe(1);
    // A heartbeat and more fetched details without a new batch refresh nothing.
    await step({ ...current, running: progress({ batches_committed: 1, conversations_imported: 3, details_fetched: 5, updated_at: "2026-12-03T10:00:09Z", import_id: "imp-9" }) });
    expect(batches()).toBe(1);
    await step({ ...current, running: progress({ batches_committed: 2, conversations_imported: 6, details_fetched: 6, import_id: "imp-9" }) });
    expect(batches()).toBe(2);
    expect(keyCalls(inv, qk.review)).toBe(0); // no analysis per batch
    expect(keyCalls(inv, ["plans"])).toBe(0);
    expect(getJob).not.toHaveBeenCalled(); // the job is followed only once the live step is over

    const lastRun: RunSummary = {
      started_at: "2026-12-03T10:00:00Z", finished_at: "2026-12-03T10:01:00Z", status: "partial", inventory_complete: false, requests: 19,
      conversations_seen: 30, details_fetched: 8, projects_seen: 7, import_id: "imp-9", snapshot_id: "snap-9", issue: null, conversations_imported: 8,
    };
    // The run ends (final inventory and verification), then its job, found failed, refreshes analysis as well.
    await step({ ...current, running: null, last_run: lastRun });
    await waitFor(() => expect(getJob).toHaveBeenCalledWith("job-ext"));
    await waitFor(() => expect(keyCalls(inv, qk.review)).toBe(1));
    expect(keyCalls(inv, qk.overlaps)).toBe(1);
    expect(keyCalls(inv, ["plans"])).toBe(2);
    expect(batches()).toBe(4);
    // Later reads of the same finished state refresh nothing more.
    await step(current);
    expect(batches()).toBe(4);
    expect(keyCalls(inv, qk.review)).toBe(1);
    // The finished job is dropped: a later CLI run's end does not read it again.
    const jobReads = getJob.mock.calls.length;
    await step({ ...current, running: progress({ run_id: "live-cli", job_id: null, job_kind: null }) });
    await step({ ...current, running: null, last_run: { ...lastRun, started_at: "2026-12-03T10:05:00Z" } });
    expect(batches()).toBe(5);
    await act(() => new Promise((r) => setTimeout(r, 50)));
    expect(getJob).toHaveBeenCalledTimes(jobReads);
  });

  it("refreshes once when a run is replaced by another, then on the new run's first batch", async () => {
    const api = createMockApi({ liveSync: "never_run" });
    const base = await api.liveSyncStatus();
    const cli = { job_id: null, job_kind: null } as const;
    let current: LiveSyncStatus = { ...base, running: progress({ ...cli, run_id: "live-a", batches_committed: 2, conversations_imported: 6 }) };
    vi.spyOn(api, "liveSyncStatus").mockImplementation(async () => structuredClone(current));
    const { queryClient } = renderApp("/conversations", { api });
    expect(await screen.findByRole("heading", { name: "Conversations" })).toBeInTheDocument();
    await reread(queryClient);
    const inv = vi.spyOn(queryClient, "invalidateQueries");
    const step = async (next: LiveSyncStatus) => {
      current = next;
      await reread(queryClient);
    };

    // A's marker is replaced by B's (A's summary lands in the same read): one end-of-run refresh, B's 0 batches none.
    const aSummary: RunSummary = {
      started_at: "2026-12-03T10:00:00Z", finished_at: "2026-12-03T10:01:00Z", status: "partial", inventory_complete: false, requests: 19,
      conversations_seen: 30, details_fetched: 8, projects_seen: 7, import_id: "imp-a", snapshot_id: "snap-a", issue: null, conversations_imported: 8,
    };
    await step({ ...current, last_run: aSummary, running: progress({ ...cli, run_id: "live-b", stage: "list", details_total: null, details_fetched: 0 }) });
    expect(keyCalls(inv, ["conversations"])).toBe(1);
    expect(keyCalls(inv, ["plans"])).toBe(1);
    // B's first batch counts from zero again, even though A had already committed two.
    await step({ ...current, running: progress({ ...cli, run_id: "live-b", batches_committed: 1, conversations_imported: 3, details_fetched: 3 }) });
    expect(keyCalls(inv, ["conversations"])).toBe(2);
    expect(keyCalls(inv, ["plans"])).toBe(1);
  });

  // Counting requests cannot show a second poller: TanStack re-arms every observer's interval on each query update,
  // so duplicate intervals line up and their fetches dedupe. The observers' own intervals are what to check.
  it.each([
    ["/import", "live-sync-run"],
    ["/", "status-live-running"],
  ])("polls the live sync status from the shell alone on %s", async (path, testId) => {
    const api = createMockApi({ liveSync: "never_run" });
    const base = await api.liveSyncStatus();
    const running: LiveSyncStatus = { ...base, running: progress({ job_id: null, job_kind: null }) };
    vi.spyOn(api, "liveSyncStatus").mockImplementation(async () => structuredClone(running));
    const { queryClient } = renderApp(path, { api });
    expect(await screen.findByTestId(testId)).toHaveTextContent("Command-line sync");
    const observers = queryClient.getQueryCache().find({ queryKey: qk.liveSync })?.observers ?? [];
    expect(observers.length).toBeGreaterThan(1); // the shell and the page both read it
    const polling = observers.filter((o) => o.options.refetchInterval !== false && o.options.refetchInterval !== undefined);
    expect(polling).toHaveLength(1);
    const interval = polling[0]?.options.refetchInterval;
    const query = queryClient.getQueryCache().find({ queryKey: qk.liveSync });
    expect(typeof interval === "function" && query ? interval(query as never) : interval).toBe(2000);
  });

  it("shows a scheduled run's batches on Overview before it ends", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const t0 = Date.parse("2026-12-03T10:00:00Z");
    vi.setSystemTime(t0);
    const api = createMockApi({ liveSync: "running_scheduled", jobDurationMs: 10_000 });
    const before = (await api.stats()).conversations_total;
    const { queryClient } = renderApp("/", { api });
    await waitFor(() => expect(screen.getByTestId("stat-Conversations")).toHaveTextContent(String(before)));
    expect(await screen.findByTestId("status-live-running")).toHaveTextContent("Scheduled sync running now · Listing conversations");
    const inv = vi.spyOn(queryClient, "invalidateQueries");
    const statusReads = vi.spyOn(api, "status");

    vi.setSystemTime(t0 + 1800); // between batches: 2 details fetched, nothing committed, so /api/status is not re-read
    await reread(queryClient);
    await waitFor(() => expect(screen.getByTestId("status-live-running")).toHaveTextContent("Reading from ChatGPT · 2 of 8 details fetched · 0 imported"));
    expect(statusReads).not.toHaveBeenCalled();
    const row = (await screen.findByText("Live sync", { selector: "p" })).closest("div.flex.gap-3") as HTMLElement;
    expect(within(row).getByText("Running")).toBeInTheDocument();

    vi.setSystemTime(t0 + 2300); // first batch of 3 new conversations committed, and their previews published
    await reread(queryClient);
    await waitFor(() => expect(screen.getByTestId("stat-Conversations")).toHaveTextContent(String(before + 3)));
    await waitFor(() => expect(screen.getByTestId("status-live-running")).toHaveTextContent("3 of 8 details fetched · 3 imported · 3 classified"));
    expect(keyCalls(inv, qk.review)).toBe(1); // the previews' classification revision

    vi.setSystemTime(t0 + 8001); // live step and pipeline both over
    await reread(queryClient);
    // The final pass's revision, and the job's end.
    await waitFor(() => expect(keyCalls(inv, qk.review)).toBe(3));
    await waitFor(() => expect(screen.getByTestId("stat-Conversations")).toHaveTextContent(String(before + 5)));
    await waitFor(() => expect(screen.queryByTestId("status-live-running")).not.toBeInTheDocument());
  });

  it("refreshes every view of a classification when the revision changes, never on a heartbeat, and not for older servers", async () => {
    const api = createMockApi({ liveSync: "never_run" });
    const base = await api.liveSyncStatus();
    let current: LiveSyncStatus = { ...base, classification_revision: "r1", running: progress({ job_id: null, job_kind: null }) };
    vi.spyOn(api, "liveSyncStatus").mockImplementation(async () => structuredClone(current));
    const { queryClient } = renderApp("/conversations", { api });
    expect(await screen.findByRole("heading", { name: "Conversations" })).toBeInTheDocument();
    await reread(queryClient);
    const inv = vi.spyOn(queryClient, "invalidateQueries");
    const step = async (next: LiveSyncStatus) => {
      current = next;
      await reread(queryClient);
    };
    const classificationKeys = [qk.review, ["conversation"], ["conversations"], qk.projects, ["search"], qk.stats];
    const counts = () => classificationKeys.map((k) => keyCalls(inv, k));

    // A heartbeat with more fetched details but no batch or revision change refreshes nothing.
    await step({ ...current, running: progress({ job_id: null, job_kind: null, details_fetched: 5, updated_at: "2026-12-03T10:00:09Z" }) });
    expect(inv).not.toHaveBeenCalled();
    // A CLI run's previews (or its final pass) change the revision: each view refreshes once.
    await step({ ...current, classification_revision: "r2" });
    expect(counts()).toEqual([1, 1, 1, 1, 1, 1]);
    expect(keyCalls(inv, qk.imports)).toBe(0); // not an inventory refresh
    await step({ ...current, running: progress({ job_id: null, job_kind: null, details_fetched: 6, updated_at: "2026-12-03T10:00:12Z" }) });
    expect(counts()).toEqual([1, 1, 1, 1, 1, 1]);

    // An older server sends no revision: nothing to follow.
    const { classification_revision: _r, ...older } = current;
    await step(older as LiveSyncStatus);
    await step({ ...older, running: progress({ job_id: null, job_kind: null, details_fetched: 7 }) } as LiveSyncStatus);
    expect(counts()).toEqual([1, 1, 1, 1, 1, 1]);
  });

  it("takes the first revision it sees as the baseline, and cancels a fetch in flight when the revision changes", async () => {
    const api = createMockApi({ liveSync: "never_run" });
    const base = await api.liveSyncStatus();
    let current: LiveSyncStatus = { ...base, classification_revision: "r1" };
    vi.spyOn(api, "liveSyncStatus").mockImplementation(async () => structuredClone(current));
    const { queryClient } = renderApp("/conversations", { api });
    // Watching from before the first status read: the pages load with that revision, so it refreshes nothing.
    const inv = vi.spyOn(queryClient, "invalidateQueries");
    expect(await screen.findByRole("heading", { name: "Conversations" })).toBeInTheDocument();
    await waitFor(() => expect(queryClient.getQueryData<LiveSyncStatus>(qk.liveSync)?.classification_revision).toBe("r1"));
    await reread(queryClient);
    expect(keyCalls(inv, qk.review)).toBe(0);
    expect(keyCalls(inv, ["conversations"])).toBe(0);

    current = { ...current, classification_revision: "r2" };
    await reread(queryClient);
    expect(keyCalls(inv, qk.review)).toBe(1);
    // A fetch that started before the publish could miss it, so it is cancelled and repeated (the default).
    const call = inv.mock.calls.find(([f]) => JSON.stringify(f?.queryKey) === JSON.stringify(qk.review));
    expect(call?.[1]).toBeUndefined();
  });

  it("refreshes after a first revision of null, once results are published", async () => {
    const api = createMockApi({ liveSync: "never_run" });
    const base = await api.liveSyncStatus();
    let current: LiveSyncStatus = { ...base, classification_revision: null };
    vi.spyOn(api, "liveSyncStatus").mockImplementation(async () => structuredClone(current));
    const { queryClient } = renderApp("/conversations", { api });
    const inv = vi.spyOn(queryClient, "invalidateQueries");
    expect(await screen.findByRole("heading", { name: "Conversations" })).toBeInTheDocument();
    await waitFor(() => expect(queryClient.getQueryData<LiveSyncStatus>(qk.liveSync)?.classification_revision).toBeNull());
    await reread(queryClient);
    expect(keyCalls(inv, qk.review)).toBe(0);
    current = { ...current, classification_revision: "r1" };
    await reread(queryClient);
    expect(keyCalls(inv, qk.review)).toBe(1);
  });

  it("shows a preview's Provisional badge away from Import mid-run, and clears it on a CLI run's final pass", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const t0 = Date.parse("2026-12-03T10:00:00Z");
    vi.setSystemTime(t0);
    // `organizer sync` started 1.5 s ago, no job: its first batch commits at 2.94 s and is previewed at 3.44 s; the run ends at 8.5 s.
    const api = createMockApi({ liveSync: "running_cli", jobDurationMs: 10_000 });
    const { queryClient } = renderApp("/conversations", { api });
    expect(await screen.findByRole("heading", { name: "Conversations" })).toBeInTheDocument();
    await waitFor(() => expect(screen.getAllByRole("row").length).toBeGreaterThan(1));
    expect(screen.queryByTestId("provisional-badge")).not.toBeInTheDocument();

    vi.setSystemTime(t0 + 3000); // committed, not classified yet: the rows appear without a badge
    await reread(queryClient);
    await waitFor(() => expect(screen.getAllByText(/\(follow-up \d\)/)).toHaveLength(3));
    expect(screen.queryByTestId("provisional-badge")).not.toBeInTheDocument();

    vi.setSystemTime(t0 + 3500);
    await reread(queryClient);
    await waitFor(() => expect(screen.getAllByTestId("provisional-badge")).toHaveLength(3));
    for (const badge of screen.getAllByTestId("provisional-badge")) expect(badge.closest("tr")).toHaveTextContent(/\(follow-up \d\)/);

    vi.setSystemTime(t0 + 8600); // the CLI finalizes and runs its final pass; no job tells the browser, the revision does
    await reread(queryClient);
    await waitFor(() => expect(screen.getAllByText(/\(follow-up \d\)/)).toHaveLength(5));
    await waitFor(() => expect(screen.queryByTestId("provisional-badge")).not.toBeInTheDocument());
  });
});

describe("conversation detail", () => {
  it("renders Hebrew messages with dir=auto and links evidence to messages", async () => {
    const user = userEvent.setup();
    renderApp("/conversations/c0a1e2b3-0022-4f00-9a00-000000000022");
    const thread = await screen.findByRole("list", { name: "Messages" });
    const msg = within(thread).getByText(/מה עורך דין בודק/);
    expect(msg).toHaveAttribute("dir", "auto");
    const evidence = screen.getByRole("button", { name: /בדיקות עורך דין ברכישת דירה/ });
    await user.click(evidence);
    await waitFor(() => expect(document.getElementById("msg-c0a1e2b3-0022-4f00-9a00-000000000022-m0")).toHaveFocus());
    expect(screen.getByRole("link", { name: /Open in ChatGPT/ })).toHaveAttribute("href", "https://chatgpt.com/c/c0a1e2b3-0022-4f00-9a00-000000000022");
  });

  it("badges a provisional result in the header and explains it in the classification summary", async () => {
    const api = createMockApi();
    const real = api.getConversation.bind(api);
    vi.spyOn(api, "getConversation").mockImplementation(async (id) => {
      const d = await real(id);
      return { ...d, conversation: { ...d.conversation, provisional: true }, result: d.result && { ...d.result, provisional: true } };
    });
    renderApp("/conversations/c0a1e2b3-0022-4f00-9a00-000000000022", { api });
    const heading = await screen.findByRole("heading", { level: 1 });
    const header = heading.closest("div.flex.flex-col") as HTMLElement;
    const badge = within(header).getByTestId("provisional-badge");
    expect(badge).toHaveTextContent("Provisional");
    // Right before the decision badge, as in every other view.
    expect(badge.nextElementSibling).toHaveAttribute("data-decision");
    expect(await screen.findByTestId("provisional-note")).toHaveTextContent(/final analysis after the sync replaces it/);
  });

  it("shows neither for a final result", async () => {
    renderApp("/conversations/c0a1e2b3-0022-4f00-9a00-000000000022");
    await screen.findByRole("list", { name: "Messages" });
    expect(screen.queryByTestId("provisional-badge")).not.toBeInTheDocument();
    expect(screen.queryByTestId("provisional-note")).not.toBeInTheDocument();
  });
});

describe("search palette", () => {
  it("badges a provisional result", async () => {
    const user = userEvent.setup();
    const api = createMockApi();
    const real = api.search.bind(api);
    vi.spyOn(api, "search").mockImplementation(async (...args) => {
      const r = await real(...args);
      return { items: r.items.map((it, i) => ({ ...it, provisional: i === 0 })) };
    });
    renderApp("/", { api });
    await user.click(await screen.findByRole("button", { name: "Search conversations" }));
    await user.type(screen.getByPlaceholderText("Search in Hebrew or English…"), "nozzle");
    const options = await screen.findAllByRole("option", {}, { timeout: 3000 });
    const conversations = options.filter((o) => o.getAttribute("data-value")?.startsWith("conv-"));
    expect(conversations.length).toBeGreaterThan(1);
    expect(within(conversations[0] as HTMLElement).getByTestId("provisional-badge")).toHaveTextContent("Provisional");
    expect(screen.getAllByTestId("provisional-badge")).toHaveLength(1);
  });
});

describe("plan", () => {
  it("disables automatic apply in dry-run and explains why", async () => {
    renderApp("/plan");
    const apply = await screen.findByRole("button", { name: /Apply automatically/ });
    expect(apply).toBeDisabled();
    expect(await screen.findByText(/Dry-run mode: execution.dry_run is on/)).toBeInTheDocument();
    expect(screen.getByText(/verification happens on the/i)).toBeInTheDocument();
  });

  it("marks an item applied", async () => {
    const user = userEvent.setup();
    const api = createMockApi();
    const mark = vi.spyOn(api, "markPlanItem");
    renderApp("/plan", { api });
    const buttons = await screen.findAllByRole("button", { name: /Mark applied/ });
    await user.click(buttons[0] as HTMLElement);
    await waitFor(() => expect(mark).toHaveBeenCalledWith("plan-0003", expect.any(String), "marked_applied"));
  });
});

describe("settings", () => {
  it("rejects an auto-move threshold below 0.90 before calling the API", async () => {
    const user = userEvent.setup();
    const api = createMockApi();
    const update = vi.spyOn(api, "updateSettings");
    renderApp("/settings", { api });
    const field = await screen.findByLabelText("Auto-move threshold");
    await user.clear(field);
    await user.type(field, "0.8");
    await user.click(screen.getByRole("button", { name: /Save/ }));
    expect(await screen.findByText(/Cannot be below 0.90/)).toBeInTheDocument();
    expect(update).not.toHaveBeenCalled();
  });
});
