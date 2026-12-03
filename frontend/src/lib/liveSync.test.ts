import { describe, expect, it } from "vitest";

import { parseRetryAfter } from "../api/errors";
import type { LiveSyncStatus } from "../api/types";
import { COOKIE_FILE_VAR, TOKEN_FILE_VAR, credentialVarsFor, issueHint, syncBlockedReason } from "./liveSync";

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

describe("pause and credential echo", () => {
  it("shows Paused when scheduled runs are paused", async () => {
    const { liveSyncBadge } = await import("./liveSync");
    expect(liveSyncBadge({ ...base, configured: true, paused: true }).label).toBe("Paused");
  });
  it("has a hint for credential_echo", () => {
    expect(issueHint({ code: "credential_echo" })).toMatch(/skipped and not stored/);
  });
});
