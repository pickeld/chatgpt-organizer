import { describe, expect, it } from "vitest";

import { parseRetryAfter } from "../api/errors";
import type { LiveSyncProgress, LiveSyncStatus, RunSummary } from "../api/types";
import {
  COOKIE_FILE_VAR,
  TOKEN_FILE_VAR,
  credentialVarsFor,
  detailsText,
  issueHint,
  keptText,
  liveAnnouncement,
  liveEndAnnouncement,
  liveProgressFraction,
  liveProgressText,
  liveRunLabel,
  liveSyncBadge,
  liveSyncPollMs,
  syncBlockedReason,
} from "./liveSync";

const base: LiveSyncStatus = {
  enabled: true,
  configured: false,
  auth_mode: "bearer_only",
  probe_modes: [],
  last_run: null,
  retry_at: null,
  last_probe: { bearer_only: null, session_context: null },
};

describe("live sync hints", () => {
  it("names the cookie, not the token, for session_context", () => {
    expect(credentialVarsFor("session_context")).toBe(COOKIE_FILE_VAR);
    expect(syncBlockedReason({ ...base, auth_mode: "session_context" })).toContain(COOKIE_FILE_VAR);
    expect(syncBlockedReason({ ...base, auth_mode: "session_context" })).not.toContain(TOKEN_FILE_VAR);
  });

  it("offers token or cookie for bearer_only", () => {
    const reason = syncBlockedReason(base) ?? "";
    expect(reason).toContain(TOKEN_FILE_VAR);
    expect(reason).toContain(COOKIE_FILE_VAR);
  });

  it("token_expired names both kinds of credential", () => {
    expect(issueHint({ code: "token_expired" })).toMatch(/access token or session cookie/);
  });

  it("the disabled hint says the endpoints are unofficial", () => {
    expect(syncBlockedReason({ ...base, enabled: false })).toMatch(/not a supported OpenAI API/);
  });
});

describe("parseRetryAfter", () => {
  const now = Date.parse("2026-12-03T10:00:00Z");
  it("reads delta seconds and HTTP-dates", () => {
    expect(parseRetryAfter("120", now)).toBe("2026-12-03T10:02:00.000Z");
    expect(parseRetryAfter("Thu, 03 Dec 2026 11:00:00 GMT", now)).toBe("2026-12-03T11:00:00.000Z");
  });
  it("caps absurd deltas instead of throwing", () => {
    expect(() => parseRetryAfter("99999999999999", now)).not.toThrow();
    expect(parseRetryAfter("99999999999999", now)).toBe(new Date(now + 7 * 24 * 3600 * 1000).toISOString());
  });
  it("rejects fractional values", () => {
    expect(parseRetryAfter("1.5", now)).toBeNull();
  });
});

describe("live run progress", () => {
  const run: LiveSyncProgress = {
    run_id: "live_1",
    job_id: "job_1",
    job_kind: "chatgpt_sync",
    started_at: "2026-12-03T10:00:00Z",
    updated_at: "2026-12-03T10:03:00Z",
    stage: "fetch",
    conversations_seen: 1840,
    details_total: 2500,
    details_fetched: 1063,
    conversations_imported: 1050,
    batches_committed: 21,
    requests: 1084,
    import_id: "imp_1",
  };
  const summary: RunSummary = {
    started_at: "2026-12-03T09:00:00Z", finished_at: "2026-12-03T09:10:00Z", status: "succeeded", inventory_complete: true, requests: 9,
    conversations_seen: 20, details_fetched: 2, projects_seen: 3, import_id: "imp_0", snapshot_id: "snap_0", issue: null, conversations_imported: 2,
  };

  it("reads stage, fetched of total and imported, with grouped numbers", () => {
    expect(liveProgressText(run)).toBe("Reading from ChatGPT · 1,063 of 2,500 details fetched · 1,050 imported");
    expect(liveProgressFraction(run)).toBeCloseTo(0.4252);
  });

  it("is indeterminate while listing, and says how many conversations were listed", () => {
    const listing = { ...run, stage: "list" as const, details_total: null, details_fetched: 0, conversations_imported: 0, batches_committed: 0 };
    expect(liveProgressFraction(listing)).toBeNull();
    expect(liveProgressText(listing)).toBe("Listing conversations · 1,840 conversations listed");
    expect(liveProgressText({ ...listing, conversations_seen: 0 })).toBe("Listing conversations");
  });

  it("treats a known empty queue as done, never NaN", () => {
    const empty = { ...run, stage: "import" as const, details_total: 0, details_fetched: 0, conversations_imported: 0 };
    expect(liveProgressFraction(empty)).toBe(1);
    expect(liveProgressText(empty)).toBe("Finishing the import · No details to fetch · 0 imported");
    expect(liveProgressText(empty)).not.toMatch(/NaN/);
  });

  it("uses the singular for one", () => {
    expect(detailsText({ details_total: 1, details_fetched: 1 })).toBe("1 of 1 detail fetched");
    expect(detailsText({ details_total: null, details_fetched: 1 })).toBe("1 detail fetched");
    expect(keptText(1)).toBe("1 conversation imported before the run stopped was kept.");
    expect(keptText(12)).toBe("12 conversations imported before the run stopped were kept.");
    expect(keptText(null)).toBeNull();
    expect(keptText(undefined)).toBeNull();
    expect(keptText(0)).toBeNull(); // a partial stop whose fetched details were all stale kept nothing
  });

  it("announces a watched run's end, with its count only when the summary is that run's", () => {
    const sched = { ...run, job_kind: "sync" as const };
    expect(liveEndAnnouncement(sched, { started_at: run.started_at, conversations_imported: 8 })).toBe("Scheduled sync finished. 8 conversations imported.");
    expect(liveEndAnnouncement(sched, { started_at: "2026-12-03T09:00:00Z", conversations_imported: 8 })).toBe("Scheduled sync finished.");
    expect(liveEndAnnouncement({ ...run, job_kind: null }, { started_at: run.started_at, conversations_imported: 1 })).toBe("Command-line sync finished. 1 conversation imported.");
    expect(liveEndAnnouncement(sched, null)).toBe("Scheduled sync finished.");
  });

  it("badges a run in progress as Running, not the previous outcome", () => {
    const failed: LiveSyncStatus = { ...base, configured: true, last_run: { ...summary, status: "failed" } };
    expect(liveSyncBadge(failed).label).toBe("Failed");
    expect(liveSyncBadge({ ...failed, running: run })).toEqual({ label: "Running", variant: "info" });
    expect(liveSyncBadge({ ...failed, enabled: false, running: run }).label).toBe("Off");
  });

  it("names who started the run", () => {
    expect(liveRunLabel({ job_kind: "chatgpt_sync" })).toBe("Live sync");
    expect(liveRunLabel({ job_kind: "sync" })).toBe("Scheduled sync");
    expect(liveRunLabel({ job_kind: null })).toBe("Command-line sync");
  });

  it("announces stages and batches, not single details", () => {
    const a = liveAnnouncement(run);
    expect(liveAnnouncement({ ...run, details_fetched: run.details_fetched + 1, updated_at: "2026-12-03T10:03:02Z" })).toBe(a);
    expect(liveAnnouncement({ ...run, batches_committed: 22, conversations_imported: 1100 })).not.toBe(a);
    expect(liveAnnouncement({ ...run, stage: "verify" })).not.toBe(a);
  });

  it("polls fast while a run is active, slower while one could start, slow otherwise", () => {
    expect(liveSyncPollMs({ ...base, configured: true, running: run })).toBe(2000);
    expect(liveSyncPollMs({ ...base, configured: true, running: null })).toBe(10_000);
    expect(liveSyncPollMs({ ...base, configured: true })).toBe(10_000); // older servers omit `running`
    expect(liveSyncPollMs({ ...base, enabled: false, configured: true })).toBe(60_000);
    expect(liveSyncPollMs(base)).toBe(60_000);
    expect(liveSyncPollMs(undefined)).toBe(60_000);
  });

  it("no longer claims nothing changed when a batch fails to import", () => {
    expect(issueHint({ code: "import_failed" })).not.toMatch(/nothing changed/);
    expect(issueHint({ code: "import_failed" })).toMatch(/Batches imported before it were kept/);
  });
});

describe("pause and credential echo", () => {
  it("shows Paused when scheduled runs are paused", () => {
    expect(liveSyncBadge({ ...base, configured: true, paused: true }).label).toBe("Paused");
  });
  it("has a hint for credential_echo", () => {
    expect(issueHint({ code: "credential_echo" })).toMatch(/skipped and not stored/);
  });
});
