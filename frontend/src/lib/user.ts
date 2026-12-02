import type { MeResponse } from "@/api/types";

/** Display name from `/auth/me` (the backend returns a string; tolerate an object). */
export function userName(me: MeResponse | undefined): string {
  const u = me?.user;
  if (!u) return "user";
  if (typeof u === "string") return u;
  return u.username ?? u.name ?? "user";
}
