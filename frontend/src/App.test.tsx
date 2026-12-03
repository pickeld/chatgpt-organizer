import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { ApiError } from "@/api/errors";
import { createMockApi } from "@/api/mock";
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
    expect(await screen.findByRole("heading", { name: "Overview" })).toBeInTheDocument();
  });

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
