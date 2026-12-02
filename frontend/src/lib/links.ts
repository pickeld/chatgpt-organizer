/** chatgpt.com project URL → project id (`/g/g-p-<32 hex>-<slug>/project`), or null. */
export function parseProjectUrl(url: string): string | null {
  const m = /\/g\/(g-p-[0-9a-f]{32})(?:-[^/]*)?(?:\/|$)/i.exec(url.trim());
  return m?.[1]?.toLowerCase() ?? null;
}

/** Only same-app relative paths are accepted as a post-login target (no open redirects). */
export function safeNext(next: string | null): string {
  if (!next || !next.startsWith("/") || next.startsWith("//") || next.startsWith("/\\") || next.startsWith("/login")) return "/";
  return next;
}

/** Only http(s) links to chatgpt.com are rendered as "Open in ChatGPT" (links come from the backend). */
export function safeChatgptLink(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const u = new URL(url);
    if (u.protocol !== "https:" && u.protocol !== "http:") return null;
    if (u.hostname !== "chatgpt.com" && !u.hostname.endsWith(".chatgpt.com") && u.hostname !== "chat.openai.com") return null;
    return u.toString();
  } catch {
    return null;
  }
}
