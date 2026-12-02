import type { Status } from "@/api/types";

/** Why automatic apply is unavailable, from /api/status. Empty = allowed (the backend still re-checks). */
export function applyBlockers(status: Status | undefined): string[] {
  if (!status) return ["status unknown"];
  const reasons: string[] = [];
  if (status.mode === "dry_run") reasons.push("Dry-run mode: execution.dry_run is on, so nothing is changed in ChatGPT.");
  if (!status.write_adapter.enabled || status.write_adapter.kill_switch)
    reasons.push(status.write_adapter.reason ? `Write adapter: ${status.write_adapter.reason}` : "No authorized write adapter is enabled.");
  if (!status.calibration_gate.open) reasons.push(...status.calibration_gate.reasons.map((r) => `Release gate: ${r}`));
  return reasons;
}
