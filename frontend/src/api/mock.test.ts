/** The mock must behave like the backend contract (docs/API.md), since dev mode and the UI tests rely on it. */
import { ApiError } from "./errors";
import { createMockApi } from "./mock";
import { PROJECT_IDS } from "./mock-data";
import { DECISIONS } from "./types";

describe("mock API", () => {
  it("computes /stats from its own data (real counts, consistent totals)", async () => {
    const api = createMockApi();
    const s = await api.stats();
    const decided = DECISIONS.reduce((acc, d) => acc + (s.decisions[d] ?? 0), 0);
    expect(decided).toBe(s.classified);
    expect(s.assigned + s.unassigned).toBe(s.conversations_total);
    expect(s.projects_named + s.projects_unnamed).toBe(s.projects_total);
    expect(s.confidence_histogram.bins).toHaveLength(10);
    expect(s.confidence_histogram.bins.reduce((a, b) => a + b.count, 0)).toBe(s.classified);
    const langs = Object.values(s.languages).reduce((a, b) => a + (b ?? 0), 0);
    expect(langs).toBe(s.conversations_total);
    expect(s.review_open).toBe((await api.listReview()).total);
  });

  it("turns review decisions into labels and plan items (skip creates no label)", async () => {
    const api = createMockApi();
    const before = await api.getCalibration();
    const queue = await api.listReview();
    const [first, second] = queue.items;
    const r1 = await api.submitReview(first!.conversation.id, { action: "accept" });
    expect(r1.label_id).not.toBeNull();
    const r2 = await api.submitReview(second!.conversation.id, { action: "skip" });
    expect(r2.label_id).toBeNull();
    const after = await api.getCalibration();
    expect(after.labels.total).toBe(before.labels.total + 1);
    expect((await api.listReview()).total).toBe(queue.total - 2);
    const plan = await api.getPlan("plan-0003");
    expect(plan.items.some((i) => i.entity_id === first!.conversation.id && i.status === "pending")).toBe(true);
  });

  it("rejects choosing a project that does not exist", async () => {
    const api = createMockApi();
    const { items } = await api.listReview();
    await expect(api.submitReview(items[0]!.conversation.id, { action: "choose", project_id: "g-p-nope" })).rejects.toMatchObject({ status: 422 });
  });

  it("refuses to apply in dry-run with reasons (409)", async () => {
    const api = createMockApi();
    const err = (await api.applyPlan("plan-0003").catch((e: unknown) => e)) as ApiError;
    expect(err).toBeInstanceOf(ApiError);
    expect(err.status).toBe(409);
    expect(err.reasons).toContain("execution.dry_run is true");
  });

  it("refuses conflicting or unsupported rollbacks (409) and allows a possible one", async () => {
    const api = createMockApi();
    await expect(api.rollbackOperation("op-0002")).rejects.toMatchObject({ status: 409 });
    await expect(api.rollbackOperation("op-0001")).rejects.toMatchObject({ status: 409 });
    expect((await api.rollbackOperation("op-0003")).status).toBe("rolled_back");
  });

  it("enforces the 0.90 auto-move hard minimum", async () => {
    const api = createMockApi();
    await expect(api.updateSettings({ classification: { auto_move_threshold: 0.85 } })).rejects.toMatchObject({ status: 422 });
    const s = await api.updateSettings({ classification: { auto_move_threshold: 0.93 } });
    expect(s.classification.auto_move_threshold).toBe(0.93);
  });

  it("accepts project names by chatgpt.com URL and keeps the previous name as an alias", async () => {
    const api = createMockApi();
    const res = await api.submitProjectMetadata([
      { url: `https://chatgpt.com/g/${PROJECT_IDS.hom}-home/project`, name: "דירה ומשכנתא", sharing_status: "private" },
      { url: "https://example.com/x" },
    ]);
    expect(res.updated).toBe(1);
    expect(res.errors).toHaveLength(1);
    const p = (await api.listProjects()).find((x) => x.id === PROJECT_IDS.hom);
    expect(p).toMatchObject({ current_name: "דירה ומשכנתא", name_known: true, sharing_status: "private" });
    await api.patchProject(PROJECT_IDS.hom, { name: "Home buying" });
    const detail = await api.getProject(PROJECT_IDS.hom);
    expect(detail.aliases.map((a) => a.alias)).toContain("דירה ומשכנתא");
  });

  it("returns 401 for every call when logged out", async () => {
    const api = createMockApi({ loggedIn: false });
    await expect(api.stats()).rejects.toMatchObject({ status: 401 });
    await api.login("admin", "pw");
    await expect(api.stats()).resolves.toBeTruthy();
  });

  it("progresses jobs through named stages", async () => {
    const api = createMockApi({ jobDurationMs: 40 });
    const { job_id } = await api.runPipeline();
    const first = await api.getJob(job_id);
    expect(["queued", "running"]).toContain(first.status);
    await new Promise((r) => setTimeout(r, 60));
    const done = await api.getJob(job_id);
    expect(done).toMatchObject({ status: "succeeded", progress: 1, stage: "plan" });
  });
});
