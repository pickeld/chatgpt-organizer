/** The mock must behave like the backend contract (docs/API.md), since dev mode and the UI tests rely on it. */
import { ApiError } from "./errors";
import { createMockApi } from "./mock";
import { PROJECT_IDS } from "./mock-data";
import { DECISIONS, PROBE_OPERATIONS, type ProbeReport, type RunSummary } from "./types";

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

  describe("live sync", () => {
    const settle = async (api: ReturnType<typeof createMockApi>, jobId: string) => {
      await new Promise((r) => setTimeout(r, 60));
      return api.getJob(jobId);
    };

    it("refuses sync and probe while off and unconfigured (409), and mirrors the state in /status", async () => {
      const api = createMockApi({ liveSync: "off" });
      const live = await api.liveSyncStatus();
      expect(live).toMatchObject({ enabled: false, configured: false, probe_modes: [], last_run: null, retry_at: null });
      expect(live.last_probe).toEqual({ bearer_only: null, session_context: null });
      expect((await api.status()).live_sync).toEqual(live);
      await expect(api.startLiveSync()).rejects.toMatchObject({ status: 409 });
      await expect(api.startLiveSyncProbe("bearer_only")).rejects.toMatchObject({ status: 409 });
    });

    it("probes while sync is off and keeps a sanitized receipt per mode", async () => {
      const api = createMockApi({ liveSync: "off_configured", jobDurationMs: 40 });
      await expect(api.startLiveSync()).rejects.toMatchObject({ status: 409 });
      await expect(api.startLiveSyncProbe("session_context")).rejects.toMatchObject({ status: 409 });
      const { job_id } = await api.startLiveSyncProbe("bearer_only");
      expect((await api.getJob(job_id)).kind).toBe("chatgpt_probe");
      const done = await settle(api, job_id);
      expect(done.status).toBe("succeeded");
      const report = (done.result as { probe: ProbeReport }).probe;
      expect(report.auth_mode).toBe("bearer_only");
      expect(report.rows.map((r) => r.operation).sort()).toEqual([...PROBE_OPERATIONS].sort());
      expect(report.rows.find((r) => r.operation === "list_project_conversations")).toMatchObject({ ok: null, reason: "no_sample" });
      const live = await api.liveSyncStatus();
      expect(live.last_probe.bearer_only).toEqual(report);
      expect(live.last_probe.session_context).toBeNull();
      expect(live.last_run).toBeNull();
      const receipt = JSON.stringify(live.last_probe);
      for (const c of (await api.listConversations({ limit: 100 })).items) expect(receipt).not.toContain(c.id);
    });

    it("imports through a sync job with unverified coverage and records the run", async () => {
      const api = createMockApi({ liveSync: "never_run", jobDurationMs: 40 });
      const before = await api.listImports();
      const { job_id } = await api.startLiveSync();
      expect(["queued", "running"]).toContain((await api.getJob(job_id)).status);
      expect(await api.startLiveSync()).toEqual({ job_id }); // deduped while running
      const done = await settle(api, job_id);
      expect(done).toMatchObject({ kind: "chatgpt_sync", status: "succeeded", stage: "classify" });
      const run = (done.result as { live_sync: RunSummary }).live_sync;
      expect(run).toMatchObject({ status: "partial", inventory_complete: false, issue: { code: "coverage_unverified" } });
      const imports = await api.listImports();
      expect(imports).toHaveLength(before.length + 1);
      expect(imports[0]).toMatchObject({ id: run.import_id, source_name: "ChatGPT live sync", status: "succeeded" });
      expect((await api.liveSyncStatus()).last_run).toEqual(run);
    });

    it("fails a sync job on an expired token without importing", async () => {
      const api = createMockApi({ liveSync: "token_expired", jobDurationMs: 40 });
      const before = (await api.listImports()).length;
      const { job_id } = await api.startLiveSync();
      const done = await settle(api, job_id);
      expect(done.status).toBe("failed");
      expect(done.error).toMatch(/token_expired/);
      const live = await api.liveSyncStatus();
      expect(live.last_run).toMatchObject({ status: "failed", import_id: null, issue: { code: "token_expired", http_status: 401 } });
      expect((await api.listImports()).length).toBe(before);
    });

    it("answers 429 with Retry-After on both POSTs during a cooldown", async () => {
      const api = createMockApi({ liveSync: "rate_limited" });
      const live = await api.liveSyncStatus();
      expect(Date.parse(live.retry_at ?? "")).toBeGreaterThan(Date.now());
      for (const start of [() => api.startLiveSync(), () => api.startLiveSyncProbe("bearer_only")]) {
        const err = (await start().catch((e: unknown) => e)) as ApiError;
        expect(err.status).toBe(429);
        expect(Number(err.retryAfter)).toBeGreaterThan(0);
      }
    });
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
