import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { createMockApi } from "@/api/mock";
import { renderWithProviders } from "@/test/render";

import ReviewPage from "./Review";

/** Title of the conversation shown in the detail pane. */
function currentTitle(): string {
  return within(screen.getByTestId("review-detail")).getByRole("heading", { level: 2 }).textContent ?? "";
}

async function setup(undoWindowMs = 0) {
  const api = createMockApi({ latencyMs: 0 });
  const submit = vi.spyOn(api, "submitReview");
  const user = userEvent.setup();
  renderWithProviders(<ReviewPage undoWindowMs={undoWindowMs} />, { api, route: "/review" });
  await screen.findByTestId("review-detail");
  const initial = await api.listReview();
  return { api, submit, user, initial };
}

describe("Review queue keyboard triage", () => {
  it("moves with j/k and arrow keys", async () => {
    const { user, initial } = await setup();
    const titles = initial.items.map((i) => i.conversation.title);
    expect(currentTitle()).toBe(titles[0]);
    await user.keyboard("j");
    expect(currentTitle()).toBe(titles[1]);
    await user.keyboard("{ArrowDown}");
    expect(currentTitle()).toBe(titles[2]);
    await user.keyboard("k");
    expect(currentTitle()).toBe(titles[1]);
    await user.keyboard("{ArrowUp}{ArrowUp}");
    expect(currentTitle()).toBe(titles[0]);
  });

  it("accepts with Enter and optimistically advances to the next item", async () => {
    const { user, submit, initial, api } = await setup();
    const first = initial.items[0];
    const second = initial.items[1];
    await user.keyboard("{Enter}");
    expect(currentTitle()).toBe(second?.conversation.title);
    await waitFor(() => expect(submit).toHaveBeenCalledWith(first?.conversation.id, { action: "accept" }));
    expect(screen.getByTestId("review-progress")).toHaveTextContent(`1 of ${initial.total} reviewed`);
    expect((await api.listReview()).total).toBe(initial.total - 1);
  });

  it("maps a, n, s and digit keys to review actions", async () => {
    const { user, submit, initial } = await setup();
    const [a, b, c, d] = initial.items;
    await user.keyboard("a");
    await user.keyboard("n");
    await user.keyboard("s");
    // Choose candidate 2 of the fourth item.
    const second = d?.result.candidates[1];
    await user.keyboard("2");
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(4));
    expect(submit).toHaveBeenNthCalledWith(1, a?.conversation.id, { action: "accept" });
    expect(submit).toHaveBeenNthCalledWith(2, b?.conversation.id, { action: "no_match" });
    expect(submit).toHaveBeenNthCalledWith(3, c?.conversation.id, { action: "skip" });
    const expected =
      second?.project_id === "NO_MATCH"
        ? { action: "no_match" }
        : second?.project_id === d?.result.target_project_id
          ? { action: "accept" }
          : { action: "choose", project_id: second?.project_id };
    expect(submit).toHaveBeenNthCalledWith(4, d?.conversation.id, expected);
  });

  it("undoes the last decision with u while it is still pending", async () => {
    const { user, submit, initial } = await setup(60_000);
    const first = initial.items[0];
    await user.keyboard("a");
    expect(currentTitle()).not.toBe(first?.conversation.title);
    await user.keyboard("u");
    expect(currentTitle()).toBe(first?.conversation.title);
    expect(screen.getByTestId("review-progress")).toHaveTextContent(`0 of ${initial.total} reviewed`);
    expect(submit).not.toHaveBeenCalled();
  });

  it("commits a pending decision when the next one is made", async () => {
    const { user, submit, initial } = await setup(60_000);
    await user.keyboard("a");
    expect(submit).not.toHaveBeenCalled();
    await user.keyboard("s");
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit).toHaveBeenCalledWith(initial.items[0]?.conversation.id, { action: "accept" });
  });

  it("opens the shortcut help with ?", async () => {
    const { user } = await setup();
    await user.keyboard("?");
    expect(await screen.findByRole("dialog", { name: "Keyboard shortcuts" })).toBeInTheDocument();
  });

  it("ignores shortcuts while typing in a text field", async () => {
    const { user, submit, initial } = await setup();
    const input = document.createElement("input");
    document.body.appendChild(input);
    input.focus();
    await user.keyboard("jan");
    expect(currentTitle()).toBe(initial.items[0]?.conversation.title);
    expect(submit).not.toHaveBeenCalled();
    input.remove();
  });

  it("restores an item and shows an error when saving fails", async () => {
    const { user, submit, initial } = await setup();
    submit.mockRejectedValueOnce(new Error("disk full"));
    await act(async () => {
      await user.keyboard("a");
    });
    await waitFor(() => expect(currentTitle()).toBe(initial.items[1]?.conversation.title));
    await waitFor(() => expect(screen.getByTestId("review-progress")).toHaveTextContent(`0 of ${initial.total} reviewed`));
    expect(await screen.findByText("Could not save the decision")).toBeInTheDocument();
  });

  it("shows a cleared state when the queue is done", async () => {
    const { user, initial } = await setup();
    for (let i = 0; i < initial.total; i++) await user.keyboard("s");
    expect(await screen.findByText("Queue cleared")).toBeInTheDocument();
  });
});
