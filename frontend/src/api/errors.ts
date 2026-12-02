/** Typed error thrown by every API call (real or mock). */
export class ApiError extends Error {
  readonly status: number;
  /** `detail` from the `{"detail": ...}` error body, when present. */
  readonly detail: string;
  /** Extra reasons (e.g. 409 from apply/rollback: `{detail, reasons: []}`). */
  readonly reasons: string[];
  readonly body: unknown;

  constructor(status: number, detail: string, options: { reasons?: string[]; body?: unknown } = {}) {
    super(detail || `HTTP ${status}`);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.reasons = options.reasons ?? [];
    this.body = options.body;
  }

  get isUnauthorized(): boolean {
    return this.status === 401;
  }

  get isConflict(): boolean {
    return this.status === 409;
  }

  get isNetwork(): boolean {
    return this.status === 0;
  }
}

export function isApiError(e: unknown): e is ApiError {
  return e instanceof ApiError;
}

/** Human-readable message for any thrown value. */
export function errorMessage(e: unknown): string {
  if (isApiError(e)) {
    if (e.status === 0) return "Cannot reach the server. Check that the organizer backend is running.";
    if (e.status === 429) return e.detail || "Too many attempts. Wait a moment and try again.";
    return e.detail || `Request failed (HTTP ${e.status})`;
  }
  if (e instanceof Error) return e.message;
  return String(e);
}

/**
 * Turn a FastAPI error body into (detail, reasons). Handles `{detail: str}`, `{detail: str, reasons: []}`,
 * `{detail: {detail, reasons}}` (HTTPException with a dict) and 422 validation arrays.
 */
export function parseErrorBody(status: number, body: unknown): { detail: string; reasons: string[] } {
  const fallback = `Request failed (HTTP ${status})`;
  if (body == null) return { detail: fallback, reasons: [] };
  if (typeof body === "string") return { detail: body.trim() || fallback, reasons: [] };
  if (typeof body !== "object") return { detail: fallback, reasons: [] };
  const obj = body as Record<string, unknown>;
  const reasons = toStringList(obj.reasons);
  const d = obj.detail;
  if (typeof d === "string") return { detail: d, reasons };
  if (Array.isArray(d)) {
    // Pydantic validation errors: [{loc: [...], msg: "..."}]
    const msgs = d.map((x) => {
      if (x && typeof x === "object") {
        const v = x as { loc?: unknown[]; msg?: unknown };
        const loc = Array.isArray(v.loc) ? v.loc.filter((p) => p !== "body").join(".") : "";
        return [loc, typeof v.msg === "string" ? v.msg : ""].filter(Boolean).join(": ");
      }
      return String(x);
    });
    return { detail: msgs.join("; ") || fallback, reasons };
  }
  if (d && typeof d === "object") {
    const inner = d as Record<string, unknown>;
    return {
      detail: typeof inner.detail === "string" ? inner.detail : fallback,
      reasons: reasons.length ? reasons : toStringList(inner.reasons),
    };
  }
  return { detail: fallback, reasons };
}

function toStringList(v: unknown): string[] {
  return Array.isArray(v) ? v.map((x) => (typeof x === "string" ? x : JSON.stringify(x))) : [];
}
