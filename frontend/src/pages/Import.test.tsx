import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { ApiError } from "@/api/errors";
import { createMockApi, type LiveSyncScenario } from "@/api/mock";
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
    const { user, status, imports } = await setup("never_run");
    expect(screen.getByTestId("live-sync-badge")).toHaveTextContent("Never run");
    await waitFor(() => expect(imports).toHaveBeenCalledTimes(1));
    await user.click(syncButton());
    expect(await screen.findByTestId("live-sync-job")).toHaveTextContent("Live sync");
    await waitFor(() => expect(screen.getByTestId("live-sync-badge")).toHaveTextContent("Partial"), POLL);
    expect(status.mock.calls.length).toBeGreaterThan(1);
    await waitFor(() => expect(imports).toHaveBeenCalledTimes(2));
    expect(await screen.findByText("ChatGPT live sync", { selector: "td bdi" })).toBeInTheDocument();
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
