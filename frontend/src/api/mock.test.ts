/** The mock must behave like the backend contract (docs/API.md), since dev mode and the UI tests rely on it. */
import { ApiError } from "./errors";
import { createMockApi } from "./mock";
import { PROJECT_IDS } from "./mock-data";
import { DECISIONS, type LiveSyncProgress, PROBE_OPERATIONS, type ProbeReport, type RunSummary } from "./types";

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

    describe("batches (clock-driven)", () => {
      // Only Date is faked: the mock derives everything from the clock, and its replies are microtasks.
      const t0 = Date.parse("2026-12-03T10:00:00Z");
      const at = (ms: number) => vi.setSystemTime(t0 + ms);
      beforeEach(() => {
        vi.useFakeTimers({ toFake: ["Date"] });
        at(0);
      });
      afterEach(() => vi.useRealTimers());
      const counters = (r: LiveSyncProgress | null | undefined) => {
        if (!r) return r;
        const { updated_at: _u, ...rest } = r;
        return rest;
      };

      // 10 s job: its live step runs 1.0–6.5 s (listing to 2.1 s, details to 5.675 s, tail and finalize, verify),
      // then the pipeline. 8 details in batches of 3: the first commits at 3.44 s, the second at 4.78 s, the tail at 5.675 s.
      it("lists, then commits batches that change the inventory while the run is still going", async () => {
        const api = createMockApi({ liveSync: "never_run", jobDurationMs: 10_000 });
        const before = await api.stats();
        const importsBefore = (await api.listImports()).length;
        const { job_id } = await api.startLiveSync();

        at(1500);
        const listing = (await api.liveSyncStatus()).running;
        expect(listing).toMatchObject({ stage: "list", details_total: null, batches_committed: 0, job_id, job_kind: "chatgpt_sync", import_id: null });
        expect((await api.getJob(job_id)).stage).toBe("list");
        expect((await api.status()).live_sync.running).toMatchObject({ run_id: listing?.run_id, stage: "list" });

        at(2500);
        expect((await api.liveSyncStatus()).running).toMatchObject({ stage: "fetch", details_total: 8, details_fetched: 0, batches_committed: 0 });

        at(3500);
        const first = (await api.liveSyncStatus()).running;
        expect(first).toMatchObject({ stage: "fetch", details_fetched: 3, conversations_imported: 3, batches_committed: 1 });
        expect(first?.import_id).toBeTruthy();
        expect(counters((await api.liveSyncStatus()).running)).toEqual(counters(first)); // idempotent at the same time
        expect((await api.stats()).conversations_total).toBe(before.conversations_total + 3);
        const imports = await api.listImports();
        expect(imports).toHaveLength(importsBefore + 1);
        expect(imports[0]).toMatchObject({ id: first?.import_id, source_name: "ChatGPT live sync", status: "running", snapshot_id: null });
        const newest = (await api.listConversations({ limit: 3 })).items;
        expect(newest.every((c) => c.title?.includes("(follow-up") && c.decision === null)).toBe(true); // previews follow the commit
        const job = await api.getJob(job_id);
        expect(job).toMatchObject({ status: "running", stage: "fetch", message: "3 of 8 details fetched; 3 imported" });
        expect(job.result).toBeNull();

        at(5000);
        expect((await api.liveSyncStatus()).running).toMatchObject({ details_fetched: 6, conversations_imported: 6, batches_committed: 2, import_id: first?.import_id });
        expect((await api.stats()).conversations_total).toBe(before.conversations_total + 5);

        at(5800);
        expect((await api.liveSyncStatus()).running).toMatchObject({ stage: "import", details_fetched: 8, conversations_imported: 8, batches_committed: 3 });
        at(6300);
        expect((await api.liveSyncStatus()).running).toMatchObject({ stage: "verify", batches_committed: 3 });
        expect((await api.listImports())).toHaveLength(importsBefore + 1); // one import row for the whole run

        at(7000);
        const live = await api.liveSyncStatus();
        expect(live.running).toBeNull();
        expect(live.last_run).toMatchObject({ status: "partial", import_id: first?.import_id, details_fetched: 8, conversations_imported: 8 });
        expect((await api.listImports())[0]).toMatchObject({ status: "succeeded", snapshot_id: expect.any(String) });
        expect(await api.getJob(job_id)).toMatchObject({ status: "running", stage: "analyze" }); // the pipeline follows

        at(10_001);
        const done = await api.getJob(job_id);
        expect(done).toMatchObject({ status: "succeeded", stage: "classify" });
        expect((done.result as { live_sync: RunSummary }).live_sync).toEqual(live.last_run);
        expect((await api.listConversations({ limit: 3 })).items.every((c) => c.decision !== null)).toBe(true);
      });

      // Previews land 0.275 s after each commit: the first batch's at 3.715 s, the second's at 5.056 s; the tail
      // brings only changed conversations, which keep their final result.
      it("publishes provisional previews after each batch commits, then supersedes them when the pipeline completes", async () => {
        const api = createMockApi({ liveSync: "never_run", jobDurationMs: 10_000 });
        const rev0 = (await api.liveSyncStatus()).classification_revision;
        expect(rev0).toEqual(expect.any(String));
        const { job_id } = await api.startLiveSync();

        at(3500); // first batch committed, its previews not yet
        expect((await api.liveSyncStatus())).toMatchObject({ classification_revision: rev0, running: { batches_committed: 1, conversations_classified: 0 } });

        at(3800);
        const live1 = await api.liveSyncStatus();
        expect(live1.running).toMatchObject({ batches_committed: 1, conversations_classified: 3 });
        expect(live1.classification_revision).not.toBe(rev0);
        const fresh = (await api.listConversations({ limit: 3 })).items;
        expect(fresh.every((c) => c.title?.includes("(follow-up") && c.decision !== null && c.provisional === true)).toBe(true);
        const older = (await api.listConversations({ limit: 100 })).items.filter((c) => !c.title?.includes("(follow-up"));
        expect(older.every((c) => c.provisional === false)).toBe(true);
        const detail = await api.getConversation(fresh[0]!.id);
        expect(detail.result).toMatchObject({ provisional: true, id: expect.stringMatching(/^prv-/) });
        expect(detail.conversation.provisional).toBe(true);
        expect(await api.listConversations({ limit: 3 })).toEqual({ total: expect.any(Number), items: fresh }); // idempotent at the same time

        at(5000); // second batch committed at 4.78 s, previews at 5.056 s
        expect((await api.liveSyncStatus()).running).toMatchObject({ batches_committed: 2, conversations_classified: 3 });
        at(5800);
        const live2 = await api.liveSyncStatus();
        expect(live2.running).toMatchObject({ batches_committed: 3, conversations_classified: 5 });
        expect(live2.classification_revision).not.toBe(live1.classification_revision);

        at(7000); // the live step is over; previews stay until the job's pipeline finishes
        const ended = await api.liveSyncStatus();
        expect(ended.running).toBeNull();
        expect(ended.classification_revision).toBe(live2.classification_revision);
        const followUps = (await api.listConversations({ q: "(follow-up", limit: 100 })).items;
        expect(followUps).toHaveLength(5);
        expect(followUps.every((c) => c.provisional)).toBe(true);

        at(10_001);
        expect((await api.getJob(job_id)).status).toBe("succeeded");
        const final = await api.liveSyncStatus();
        expect(final.classification_revision).not.toBe(ended.classification_revision);
        expect((await api.listConversations({ limit: 100 })).items.some((c) => c.provisional)).toBe(false);
        const after = await api.getConversation(fresh[0]!.id);
        expect(after.result).toMatchObject({ provisional: false, id: expect.stringMatching(/^res-/) });
        expect(after.history.map((h) => h.provisional)).toEqual([false, true]); // the superseded preview keeps its flag
        expect(after.history[1]?.id).toBe(detail.result?.id);
      });

      it("refuses a review naming a replaced suggestion (409) and keeps the conversation open for the current one", async () => {
        const api = createMockApi({ liveSync: "never_run", jobDurationMs: 10_000 });
        await api.startLiveSync();
        at(3800);
        await api.liveSyncStatus(); // status and job reads advance the run, list reads do not
        const [first] = (await api.listConversations({ limit: 1 })).items;
        const preview = (await api.getConversation(first!.id)).result;
        expect(preview?.provisional).toBe(true);
        at(10_001);
        await api.listJobs(); // the job ends, and its pipeline replaces the preview
        const current = (await api.getConversation(first!.id)).result;
        expect(current?.id).not.toBe(preview?.id);
        await expect(api.submitReview(first!.id, { action: "accept", result_id: preview!.id as string })).rejects.toMatchObject({ status: 409 });
        const ok = await api.submitReview(first!.id, { action: "accept", result_id: current!.id as string });
        expect(ok.label_id).not.toBeNull();
      });

      it("catches up a late read batch by batch", async () => {
        const api = createMockApi({ liveSync: "never_run", jobDurationMs: 10_000 });
        const before = (await api.stats()).conversations_total;
        await api.startLiveSync();
        at(5800); // first read after the tail
        expect((await api.liveSyncStatus()).running).toMatchObject({ batches_committed: 3, conversations_imported: 8 });
        expect((await api.stats()).conversations_total).toBe(before + 5);
      });

      it("advances a CLI run by status reads alone, with no job", async () => {
        const api = createMockApi({ liveSync: "running_cli", jobDurationMs: 10_000 });
        const before = (await api.stats()).conversations_total;
        const first = (await api.liveSyncStatus()).running;
        expect(first).toMatchObject({ job_id: null, job_kind: null, stage: "list" });
        expect((await api.listJobs()).some((j) => j.kind === "chatgpt_sync" || j.kind === "sync")).toBe(false);
        at(3000);
        expect((await api.liveSyncStatus()).running).toMatchObject({ run_id: first?.run_id, stage: "fetch", batches_committed: 1 });
        expect((await api.stats()).conversations_total).toBe(before + 3);
        at(4000); // the first batch's previews (at 3.44 s)
        expect((await api.liveSyncStatus()).running).toMatchObject({ conversations_classified: 3 });
        expect((await api.listConversations({ limit: 3 })).items.every((c) => c.provisional)).toBe(true);
        const revision = (await api.liveSyncStatus()).classification_revision;
        at(10_000);
        const live = await api.liveSyncStatus();
        expect(live.running).toBeNull();
        expect(live.last_run).toMatchObject({ status: "partial", conversations_imported: 8, started_at: first?.started_at });
        // The CLI's final pass replaced the previews; only the revision tells a browser, as there is no job to poll.
        expect(live.classification_revision).not.toBe(revision);
        expect((await api.listConversations({ limit: 100 })).items.some((c) => c.provisional)).toBe(false);
      });

      it("shows an already-running scheduled sync as a `sync` job, finished by status polling alone", async () => {
        const api = createMockApi({ liveSync: "running_scheduled", jobDurationMs: 10_000 });
        const running = (await api.liveSyncStatus()).running;
        expect(running).toMatchObject({ job_kind: "sync", stage: "list" });
        const job = (await api.listJobs()).find((j) => j.id === running?.job_id);
        expect(job).toMatchObject({ kind: "sync", status: "running" });
        await expect(api.startLiveSync()).resolves.toBeTruthy(); // queues behind it (and will end busy)
        at(8001);
        expect((await api.liveSyncStatus()).running).toBeNull();
        expect((await api.listJobs()).find((j) => j.id === running?.job_id)).toMatchObject({ status: "succeeded" });
      });

      it("ends a sync queued behind another run as busy at once, without touching that run", async () => {
        const api = createMockApi({ liveSync: "running_cli", jobDurationMs: 10_000 });
        const cli = (await api.liveSyncStatus()).running;
        const { job_id } = await api.startLiveSync();
        at(300);
        expect(await api.getJob(job_id)).toMatchObject({ status: "running", stage: "list" });
        at(501);
        const done = await api.getJob(job_id);
        expect(done).toMatchObject({ status: "succeeded", stage: "list" }); // no detail or pipeline stage
        expect((done.result as { live_sync: RunSummary }).live_sync).toMatchObject({ status: "busy", issue: { code: "busy" } });
        expect((await api.liveSyncStatus()).running?.run_id).toBe(cli?.run_id);
        at(10_000);
        expect((await api.liveSyncStatus()).last_run).toMatchObject({ started_at: cli?.started_at, status: "partial" });
      });

      it("never reports the inbox stage for Sync now, only for the scheduled job", async () => {
        const api = createMockApi({ liveSync: "never_run", jobDurationMs: 10_000 });
        const { job_id } = await api.startLiveSync();
        at(600); // past the queued window, before the live step
        expect(await api.getJob(job_id)).toMatchObject({ status: "running", stage: "list" });
        expect((await api.liveSyncStatus()).running).toBeNull();
      });

      it("puts the run's own summary in its job result, and the scheduled job in /status", async () => {
        const api = createMockApi({ liveSync: "running_scheduled", jobDurationMs: 10_000 });
        const running = (await api.liveSyncStatus()).running;
        expect((await api.status()).scheduler.last_run).toMatchObject({ status: "running" });
        at(5000); // the live step is over; the job's pipeline is still going
        const summary = (await api.liveSyncStatus()).last_run;
        expect(summary).toMatchObject({ started_at: running?.started_at });
        at(8001);
        const job = await api.getJob(running?.job_id as string);
        expect((job.result as { live_sync: RunSummary }).live_sync).toEqual(summary);
        expect((await api.status()).scheduler.last_run).toEqual({ at: job.created_at, status: "succeeded" });
      });

      it("stops after the listing on an expired token: failed, nothing imported, no progress left behind", async () => {
        const api = createMockApi({ liveSync: "token_expired", jobDurationMs: 10_000 });
        const before = (await api.stats()).conversations_total;
        const { job_id } = await api.startLiveSync();
        at(1500);
        expect((await api.liveSyncStatus()).running).toMatchObject({ stage: "list" });
        at(2200);
        expect(await api.getJob(job_id)).toMatchObject({ status: "failed", error: expect.stringMatching(/token_expired/) });
        const live = await api.liveSyncStatus();
        expect(live.running).toBeNull();
        expect(live.last_run).toMatchObject({ status: "failed", import_id: null, conversations_imported: 0 });
        expect((await api.stats()).conversations_total).toBe(before);
      });
    });

    it("seeds a partial stop that kept its batches", async () => {
      const api = createMockApi({ liveSync: "rate_limited_partial" });
      const live = await api.liveSyncStatus();
      expect(live.last_run).toMatchObject({ status: "partial", issue: { code: "rate_limited" }, conversations_imported: 4 });
      expect((await api.listImports())[0]).toMatchObject({ id: live.last_run?.import_id, status: "succeeded" });
      await expect(api.startLiveSync()).rejects.toMatchObject({ status: 429 });
    });

    it("schedules a catch-up after the cooldown of a stop that left work over, earlier than the next tick", async () => {
      const api = createMockApi({ liveSync: "rate_limited_partial" });
      const live = await api.liveSyncStatus();
      expect(live.backlog).toBe(42);
      expect(live.next_run).toEqual({ at: new Date(Date.parse(live.retry_at as string) + 90_000).toISOString(), reason: "catch_up" });
      const { scheduler } = await api.status();
      expect(scheduler).toMatchObject({ next_run: live.next_run?.at, next_run_reason: "catch_up" });
      // A failed listing leaves the backlog unknown, not zero.
      expect(await createMockApi({ liveSync: "rate_limited" }).liveSyncStatus()).toMatchObject({ backlog: null, next_run: { reason: "catch_up" } });
    });

    it("reports the interval tick and a known or unknown backlog otherwise, and no automatic run while off", async () => {
      const succeeded = await createMockApi({ liveSync: "succeeded" }).status();
      expect(succeeded.live_sync).toMatchObject({ backlog: 0, next_run: { at: succeeded.scheduler.next_run, reason: "interval" } });
      expect(succeeded.scheduler.next_run_reason).toBe("interval");
      expect(await createMockApi({ liveSync: "never_run" }).liveSyncStatus()).toMatchObject({ backlog: null, next_run: { reason: "interval" } });
      const off = await createMockApi({ liveSync: "off_configured" }).status();
      expect(off.live_sync).toMatchObject({ next_run: null, backlog: null });
      expect(off.scheduler.next_run_reason).toBe("interval"); // the inbox tick still runs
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
