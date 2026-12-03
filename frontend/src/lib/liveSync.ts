/** Display metadata for the read-only ChatGPT live sync (labels, hints, badge state, configuration). */
import type { AuthMode, LiveSyncIssue, LiveSyncIssueCode, LiveSyncStatus, ProbeOperation } from "@/api/types";
import type { BadgeProps } from "@/components/ui/badge";
import { fmtDateTime, fmtRelative, humanize } from "@/lib/format";

type Variant = NonNullable<BadgeProps["variant"]>;

export const ENABLE_VAR = "ORGANIZER_LIVE_SYNC_ENABLED";
export const TOKEN_FILE_VAR = "ORGANIZER_CHATGPT_ACCESS_TOKEN_FILE";
export const COOKIE_FILE_VAR = "ORGANIZER_CHATGPT_SESSION_COOKIE_FILE";

/** Which secret file(s) can configure an auth mode: session_context needs the session cookie. */
export function credentialVarsFor(mode: string | null | undefined): string {
  return mode === "session_context" ? COOKIE_FILE_VAR : `${TOKEN_FILE_VAR} (or ${COOKIE_FILE_VAR})`;
}

/** Server configuration (environment only; none of it is editable in the dashboard). */
export const LIVE_SYNC_CONFIG: Array<{ name: string; what: string; secret?: boolean }> = [
  { name: ENABLE_VAR, what: "Turns scheduled and manual live imports on. Off by default; the connection check works without it." },
  { name: TOKEN_FILE_VAR, what: "File with a ChatGPT account access token (not an OpenAI API key). Or ORGANIZER_CHATGPT_ACCESS_TOKEN.", secret: true },
  { name: "ORGANIZER_CHATGPT_SESSION_COOKIE_FILE", what: "File with a ChatGPT session cookie, exchanged for a token per run. Or ORGANIZER_CHATGPT_SESSION_COOKIE.", secret: true },
  { name: "ORGANIZER_LIVE_SYNC_AUTH_MODE", what: "bearer_only (default) or session_context." },
  { name: "ORGANIZER_LIVE_SYNC_PAGE_SIZE", what: "Listing page size, 1–100 (default 100)." },
  { name: "ORGANIZER_LIVE_SYNC_MIN_INTERVAL_SECONDS", what: "Pause between requests (default 2); one request at a time." },
  { name: "ORGANIZER_LIVE_SYNC_MAX_REQUESTS_PER_RUN", what: "Hard request cap per run (default 300)." },
  { name: "ORGANIZER_LIVE_SYNC_INCLUDE_ARCHIVED", what: "Also read the archived list (default true). Off rules out a complete inventory." },
];

export const AUTH_MODE_LABELS: Record<AuthMode, string> = {
  bearer_only: "Bearer only",
  session_context: "Session context",
};

export function authModeLabel(mode: string | null | undefined): string {
  if (!mode) return "—";
  if (mode === "cookie_exchange") return "Cookie exchange";
  return AUTH_MODE_LABELS[mode as AuthMode] ?? humanize(mode);
}

export const PROBE_OPERATION_LABELS: Record<ProbeOperation, string> = {
  session_exchange: "Session exchange",
  list_conversations: "Conversation list",
  get_conversation: "One conversation",
  list_projects: "Project list",
  list_project_conversations: "Project conversations",
  list_archived_conversations: "Archived list",
};

export function operationLabel(op: string | null | undefined): string {
  if (!op) return "—";
  return PROBE_OPERATION_LABELS[op as ProbeOperation] ?? humanize(op);
}

const PROBE_REASONS: Record<string, string> = {
  no_sample: "no sample to check",
  disabled: "disabled",
  stopped: "stopped after an earlier failure",
  not_needed: "not needed in this mode",
  unsupported: "not supported",
};

export function probeReasonLabel(reason: string | null | undefined): string | null {
  if (!reason) return null;
  return PROBE_REASONS[reason] ?? ISSUE_META[reason as LiveSyncIssueCode]?.label.toLowerCase() ?? humanize(reason).toLowerCase();
}

export const ISSUE_META: Record<LiveSyncIssueCode, { label: string; hint: string; variant: Variant }> = {
  token_expired: {
    label: "Token expired",
    hint: "ChatGPT rejected the credential. Refresh the configured secret (access token or session cookie) on srv3 (see DEPLOY.md), then sync again.",
    variant: "destructive",
  },
  blocked_cloudflare: {
    label: "Blocked by Cloudflare",
    hint: "ChatGPT's Cloudflare check blocked this server. Live sync cannot proceed from this host; use the export instead.",
    variant: "destructive",
  },
  permission_denied: {
    label: "Permission denied",
    hint: "The account may not read this endpoint. Check the account and auth mode, or use the export.",
    variant: "destructive",
  },
  rate_limited: { label: "Rate limited", hint: "ChatGPT asked for a cooldown.", variant: "warning" },
  transport_error: { label: "Network error", hint: "chatgpt.com could not be reached from this server. Check its network and try again.", variant: "warning" },
  upstream_error: { label: "ChatGPT error", hint: "ChatGPT returned a server error. Try again later.", variant: "warning" },
  upstream_changed: {
    label: "Response format changed",
    hint: "ChatGPT answered in an unexpected format, so the reader stopped. Its decoder needs a review; use the export meanwhile.",
    variant: "destructive",
  },
  coverage_unverified: {
    label: "Coverage unverified",
    hint: "The run could not prove it saw every chat. Chats it did not see keep what earlier imports recorded.",
    variant: "warning",
  },
  budget_exhausted: {
    label: "Request budget used up",
    hint: "The run stopped at its request, time or size budget and imported what it read. Sync again, raise ORGANIZER_LIVE_SYNC_MAX_REQUESTS_PER_RUN, or use the export.",
    variant: "warning",
  },
  busy: { label: "Busy", hint: "Another sync or import was running. Try again in a moment.", variant: "secondary" },
  import_failed: { label: "Import failed", hint: "The fetched chats could not be imported; nothing changed.", variant: "destructive" },
  pipeline_failed: {
    label: "Processing failed",
    hint: "The import landed, but the analysis pipeline failed. Run the pipeline again from the Overview page.",
    variant: "warning",
  },
  credential_echo: {
    label: "Credential found in a chat",
    hint: "A conversation contains the live sync credential itself, so it was skipped and not stored. Remove the secret from that chat (and rotate the credential), then sync again.",
    variant: "warning",
  },
  not_configured: {
    label: "Not configured",
    hint: "No credential is provisioned for this auth mode (see Settings → Live sync).",
    variant: "warning",
  },
};

export function issueLabel(code: string): string {
  return ISSUE_META[code as LiveSyncIssueCode]?.label ?? humanize(code);
}

/** What the owner should do about an issue. `retryAt` fills in the rate-limit hint. */
export function issueHint(issue: Pick<LiveSyncIssue, "code">, retryAt?: string | null): string {
  if (issue.code === "rate_limited") return retryAt ? `ChatGPT asked for a cooldown. Retry after ${retryText(retryAt)}.` : "ChatGPT asked for a cooldown. Retry later.";
  return ISSUE_META[issue.code]?.hint ?? "Check the server log for this run.";
}

export function retryText(iso: string): string {
  return `${fmtDateTime(iso)} (${fmtRelative(iso)})`;
}

export const coolingDown = (s: Pick<LiveSyncStatus, "retry_at">, now: number = Date.now()): boolean =>
  Boolean(s.retry_at && Date.parse(s.retry_at) > now);

export const PAUSED_HINT =
  "Hourly runs are paused after an authentication, access or format error. Fix the cause, then press Sync now to resume them.";

export const DISABLED_HINT = `Live sync is off. It reads ChatGPT's internal web endpoints (not a supported OpenAI API), so confirm that use is permitted for your account and run Check connection first. To enable it, provision a credential file and set ${ENABLE_VAR}=true on the server (see DEPLOY.md).`;

/** Why "Sync now" cannot run, or null when it can. */
export function syncBlockedReason(s: LiveSyncStatus, now: number = Date.now()): string | null {
  if (!s.enabled) return DISABLED_HINT;
  if (!s.configured) return `Live sync is on, but no credential is provisioned for ${authModeLabel(s.auth_mode).toLowerCase()} mode. Set ${credentialVarsFor(s.auth_mode)} (see DEPLOY.md).`;
  if (coolingDown(s, now) && s.retry_at) return `ChatGPT asked for a cooldown. Retry after ${retryText(s.retry_at)}.`;
  return null;
}

/** The one-word state shown in the badge. */
export function liveSyncBadge(s: LiveSyncStatus, now: number = Date.now()): { label: string; variant: Variant } {
  if (!s.enabled) return { label: "Off", variant: "muted" };
  if (!s.configured) return { label: "Not configured", variant: "warning" };
  if (coolingDown(s, now)) return { label: "Cooling down", variant: "warning" };
  if (s.paused) return { label: "Paused", variant: "warning" };
  const run = s.last_run;
  if (!run) return { label: "Never run", variant: "outline" };
  switch (run.status) {
    case "succeeded":
      return { label: "Synced", variant: "success" };
    case "partial":
      return { label: "Partial", variant: "warning" };
    case "busy":
      return { label: "Busy", variant: "secondary" };
    default:
      return { label: "Failed", variant: "destructive" };
  }
}
