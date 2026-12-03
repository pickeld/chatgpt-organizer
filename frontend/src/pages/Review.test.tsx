import type { QueryClient } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import type { MockInstance } from "vitest";

import { ApiError } from "@/api/errors";
import { createMockApi } from "@/api/mock";
import { qk } from "@/api/queries";
import type { ReviewItem } from "@/api/types";
import { renderWithProviders } from "@/test/render";

import ReviewPage from "./Review";

/** Title of the conversation shown in the detail pane. */
function currentTitle(): string {
  return within(screen.getByTestId("review-detail")).getByRole("heading", { level: 2 }).textContent ?? "";
}

async function setup(undoWindowMs = 0, prepare?: (api: ReturnType<typeof createMockApi>) => void) {
  const api = createMockApi({ latencyMs: 0 });
  const submit = vi.spyOn(api, "submitReview");
  prepare?.(api);
  const user = userEvent.setup();
  const { queryClient } = renderWithProviders(<ReviewPage undoWindowMs={undoWindowMs} />, { api, route: "/review" });
  await screen.findByTestId("review-detail");
  const initial = await api.listReview();
  return { api, submit, user, initial, queryClient };
}

// Sonner's store is global, so earlier tests' toasts can still be on screen: watch the calls instead.
const toastSpies: MockInstance[] = [];
function spyToasts() {
  const spies = { info: vi.spyOn(toast, "info"), warning: vi.spyOn(toast, "warning"), error: vi.spyOn(toast, "error") };
  toastSpies.push(...Object.values(spies));
  return spies;
}
afterEach(() => {
  for (const spy of toastSpies.splice(0)) spy.mockRestore();
});

/** The request the page sends for an item: the action plus the result it showed. */
const sent = (item: ReviewItem | undefined, req: Record<string, unknown>) => ({ ...req, result_id: item?.result.id });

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
    await waitFor(() => expect(submit).toHaveBeenCalledWith(first?.conversation.id, sent(first, { action: "accept" })));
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
    expect(submit).toHaveBeenNthCalledWith(1, a?.conversation.id, sent(a, { action: "accept" }));
    expect(submit).toHaveBeenNthCalledWith(2, b?.conversation.id, sent(b, { action: "no_match" }));
    expect(submit).toHaveBeenNthCalledWith(3, c?.conversation.id, sent(c, { action: "skip" }));
    const expected =
      second?.project_id === "NO_MATCH"
        ? { action: "no_match" }
        : second?.project_id === d?.result.target_project_id
          ? { action: "accept" }
          : { action: "choose", project_id: second?.project_id };
    expect(submit).toHaveBeenNthCalledWith(4, d?.conversation.id, sent(d, expected));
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
    expect(submit).toHaveBeenCalledWith(initial.items[0]?.conversation.id, sent(initial.items[0], { action: "accept" }));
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

describe("Review queue: live sync previews", () => {
  it("badges a provisional suggestion in the list and the detail", async () => {
    const { initial } = await setup(0, (api) => {
      const real = api.listReview.bind(api);
      vi.spyOn(api, "listReview").mockImplementation(async (...args) => {
        const q = await real(...args);
        return { ...q, items: q.items.map((it, i) => (i === 0 ? { ...it, result: { ...it.result, provisional: true } } : it)) };
      });
    });
    expect(currentTitle()).toBe(initial.items[0]?.conversation.title);
    expect(within(screen.getByTestId("review-detail")).getByTestId("provisional-badge")).toHaveTextContent("Provisional");
    const list = screen.getByRole("listbox", { name: "Review queue" });
    expect(within(list).getAllByTestId("provisional-badge")).toHaveLength(1);
  });

  it("sends the suggestion it showed after the undo delay, and on a 409 brings the item back with the replacement and a note", async () => {
    const { api, user, submit, initial, queryClient } = await setup(40);
    const first = initial.items[0] as ReviewItem;
    const replacement: ReviewItem = { ...first, result: { ...first.result, id: "res-final-replacement", provisional: false } };
    // The final pass replaced the first suggestion; the server holds the replacement.
    vi.spyOn(api, "listReview").mockResolvedValue({ total: initial.total, items: [replacement, ...initial.items.slice(1)] });
    submit.mockImplementation(async (_id, req) => {
      if (req.result_id !== replacement.result.id) throw new ApiError(409, "The suggestion was replaced");
      return { ok: true, label_id: "lbl-x", next_conversation_id: null };
    });

    await user.keyboard("a");
    // A classification refresh lands while the decision waits for Undo: it must not retarget the decision.
    await act(() => queryClient.invalidateQueries({ queryKey: qk.review }));
    await waitFor(() => expect(submit).toHaveBeenCalledWith(first.conversation.id, sent(first, { action: "accept" })));
    expect(submit).toHaveBeenCalledTimes(1);

    // Refused: nothing saved, the item is back with the replacement, and it says why.
    await waitFor(() => expect(screen.getByTestId("review-progress")).toHaveTextContent(`0 of ${initial.total} reviewed`));
    await user.keyboard("k");
    expect(currentTitle()).toBe(first.conversation.title);
    expect(screen.getByTestId("review-changed")).toHaveTextContent("The suggestion changed while you were deciding");

    // Deciding again targets the replacement, and it is saved.
    await user.keyboard("a");
    await waitFor(() => expect(submit).toHaveBeenLastCalledWith(first.conversation.id, { action: "accept", result_id: replacement.result.id }));
    await waitFor(() => expect(screen.getByTestId("review-progress")).toHaveTextContent(`1 of ${initial.total} reviewed`));
    expect(screen.queryByTestId("review-changed")).not.toBeInTheDocument();
  });

  it("on a 409 for a conversation that left the queue, says it no longer needs review", async () => {
    const { api, user, submit, initial } = await setup();
    const first = initial.items[0] as ReviewItem;
    vi.spyOn(api, "listReview").mockResolvedValue({ total: initial.total - 1, items: initial.items.slice(1) });
    submit.mockRejectedValueOnce(new ApiError(409, "The suggestion was replaced"));
    const toasts = spyToasts();
    await user.keyboard("a");
    await waitFor(() => expect(toasts.info).toHaveBeenCalledWith("No longer needs review", { description: expect.stringMatching(/no longer needs review\. Nothing was saved/) }));
    expect(toasts.warning).not.toHaveBeenCalled();
    expect(screen.getAllByRole("option").some((o) => o.textContent?.includes(first.conversation.title ?? "\0"))).toBe(false);
    expect(screen.getByTestId("review-progress")).toHaveTextContent(`0 of ${initial.total - 1} reviewed`);
    expect(screen.queryByTestId("review-changed")).not.toBeInTheDocument();
  });
});

describe("Review queue: servers with and without result_id", () => {
  it("sends result_id to a server that reports `provisional`", async () => {
    const { user, submit, initial } = await setup();
    const first = initial.items[0] as ReviewItem;
    expect(first.result.provisional).toBe(false);
    await user.keyboard("a");
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[1]).toEqual({ action: "accept", result_id: first.result.id });
  });

  it("leaves result_id out for an older server, and does not retry without it after a 422", async () => {
    const { user, submit, initial } = await setup(0, (api) => {
      const real = api.listReview.bind(api);
      vi.spyOn(api, "listReview").mockImplementation(async (...args) => {
        const q = await real(...args);
        return { ...q, items: q.items.map(({ result: { provisional: _p, ...older }, ...it }) => ({ ...it, result: older })) };
      });
    });
    await user.keyboard("a");
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]?.[1]).toEqual({ action: "accept" });
    expect(submit.mock.calls[0]?.[1]).not.toHaveProperty("result_id");

    // A 422 is an error to show, not a cue to resend in another shape.
    submit.mockRejectedValueOnce(new ApiError(422, "Extra inputs are not permitted"));
    const toasts = spyToasts();
    await user.keyboard("a");
    await waitFor(() => expect(toasts.error).toHaveBeenCalledWith("Could not save the decision", expect.anything()));
    await act(() => new Promise((r) => setTimeout(r, 20)));
    expect(submit).toHaveBeenCalledTimes(2);
    expect(submit.mock.calls[1]?.[0]).toBe(initial.items[1]?.conversation.id);
  });
});

describe("Review queue: background refreshes", () => {
  const refresh = (queryClient: QueryClient) => act(() => queryClient.invalidateQueries({ queryKey: qk.review }));

  it("keeps the shown conversation when a refresh puts another at the head of the queue", async () => {
    const { api, user, submit, initial, queryClient } = await setup();
    const first = initial.items[0] as ReviewItem;
    const newcomer: ReviewItem = { ...first, conversation: { ...first.conversation, id: "conv-newcomer", title: "Newcomer" }, result: { ...first.result, id: "res-newcomer" } };
    vi.spyOn(api, "listReview").mockResolvedValue({ total: initial.total + 1, items: [newcomer, ...initial.items] });
    await refresh(queryClient);
    await waitFor(() => expect(screen.getAllByRole("option")).toHaveLength(initial.total + 1));
    expect(currentTitle()).toBe(first.conversation.title);
    await user.keyboard("a");
    await waitFor(() => expect(submit).toHaveBeenCalledWith(first.conversation.id, sent(first, { action: "accept" })));
  });

  it("does not decide a suggestion that a refresh replaced while it was shown: the next decision only acknowledges it", async () => {
    const { api, user, submit, initial, queryClient } = await setup();
    const first = initial.items[0] as ReviewItem;
    const replacement: ReviewItem = { ...first, result: { ...first.result, id: "res-final-replacement" } };
    vi.spyOn(api, "listReview").mockResolvedValue({ total: initial.total, items: [replacement, ...initial.items.slice(1)] });
    await refresh(queryClient);
    expect(await screen.findByTestId("review-changed")).toHaveTextContent("The suggestion changed while you were deciding");
    expect(currentTitle()).toBe(first.conversation.title);

    const toasts = spyToasts();
    await user.keyboard("a");
    await waitFor(() => expect(toasts.warning).toHaveBeenCalledWith("The suggestion changed", expect.anything()));
    expect(submit).not.toHaveBeenCalled();
    expect(currentTitle()).toBe(first.conversation.title);
    expect(screen.getByTestId("review-changed")).toBeInTheDocument();
    expect(screen.getByTestId("review-progress")).toHaveTextContent(`0 of ${initial.total} reviewed`);

    // Now it has been seen: the next decision targets the replacement.
    await user.keyboard("a");
    await waitFor(() => expect(submit).toHaveBeenCalledWith(first.conversation.id, { action: "accept", result_id: replacement.result.id }));
    expect(submit).toHaveBeenCalledTimes(1);
  });

  it("clears the selection and says so when the selected conversation leaves the queue, instead of showing the first one", async () => {
    const { api, user, submit, initial, queryClient } = await setup();
    await user.keyboard("j");
    const second = initial.items[1] as ReviewItem;
    expect(currentTitle()).toBe(second.conversation.title);
    const rest = initial.items.filter((i) => i !== second);
    vi.spyOn(api, "listReview").mockResolvedValue({ total: rest.length, items: rest });
    await refresh(queryClient);
    expect(await screen.findByTestId("review-selection-gone")).toHaveTextContent("no longer needs review");
    expect(within(screen.getByTestId("review-detail")).queryByRole("heading")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Accept/ })).toBeDisabled();

    // Decision keys do nothing with nothing selected; j picks the head again, on purpose.
    await user.keyboard("as");
    expect(submit).not.toHaveBeenCalled();
    await user.keyboard("j");
    expect(currentTitle()).toBe(rest[0]?.conversation.title);
    expect(screen.queryByTestId("review-selection-gone")).not.toBeInTheDocument();
  });

  it("keeps the progress through a refresh, and does not announce the counts a refresh changes", async () => {
    const { api, user, initial, queryClient } = await setup();
    const n = initial.total;
    await user.keyboard("a");
    await user.keyboard("s");
    await waitFor(() => expect(screen.getByText("2 saved this session")).toBeInTheDocument());
    const progress = screen.getByTestId("review-progress");
    const announcer = screen.getByTestId("review-announcer");
    expect(progress).toHaveTextContent(`2 of ${n} reviewed · ${n - 2} left`);
    expect(announcer).toHaveAttribute("aria-live", "polite");
    expect(announcer).toHaveTextContent(`2 of ${n} reviewed · ${n - 2} left`);
    expect(progress).not.toHaveAttribute("aria-live");

    // The server no longer queues the two saved conversations: nothing moves.
    await refresh(queryClient);
    await waitFor(() => expect(screen.getAllByRole("option")).toHaveLength(n - 2));
    expect(progress).toHaveTextContent(`2 of ${n} reviewed · ${n - 2} left`);

    // Another conversation leaves the queue in the background: the totals follow, quietly.
    const shown = currentTitle();
    const remaining = (await api.listReview()).items;
    const others = remaining.filter((i) => i.conversation.title !== shown);
    vi.spyOn(api, "listReview").mockResolvedValue({ total: remaining.length - 1, items: remaining.filter((i) => i !== others[others.length - 1]) });
    await refresh(queryClient);
    await waitFor(() => expect(progress).toHaveTextContent(`2 of ${n - 1} reviewed · ${n - 3} left`));
    expect(announcer).toHaveTextContent(`2 of ${n} reviewed · ${n - 2} left`);
  });
});
