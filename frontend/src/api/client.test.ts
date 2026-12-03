import { ApiError, errorMessage, parseErrorBody, parseRetryAfter } from "./errors";
import { buildQuery, createHttpApi, filenameFromDisposition } from "./client";

function jsonResponse(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(body === undefined ? null : JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });
}

function setup(responder: (url: string, init: RequestInit) => Response | Promise<Response>) {
  const calls: Array<{ url: string; init: RequestInit }> = [];
  const onUnauthorized = vi.fn();
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, init: init ?? {} });
    return responder(url, init ?? {});
  });
  const api = createHttpApi({ fetch: fetchMock as unknown as typeof fetch, onUnauthorized });
  return { api, calls, onUnauthorized };
}

describe("HTTP client", () => {
  it("sends same-origin credentials, JSON bodies and query strings", async () => {
    const { api, calls } = setup(() => jsonResponse(200, { total: 0, items: [] }));
    await api.listConversations({ q: "משכנתא", project_id: "none", limit: 25, offset: 0, decision: undefined });
    expect(calls[0]?.url).toBe(`/api/conversations?q=${encodeURIComponent("משכנתא")}&project_id=none&limit=25&offset=0`);
    expect(calls[0]?.init.credentials).toBe("same-origin");

    await api.submitReview("c 1", { action: "choose", project_id: "g-p-x" });
    expect(calls[1]?.url).toBe("/api/review/c%201");
    expect(calls[1]?.init.method).toBe("POST");
    expect(JSON.parse(String(calls[1]?.init.body))).toEqual({ action: "choose", project_id: "g-p-x" });
    expect((calls[1]?.init.headers as Record<string, string>)["Content-Type"]).toBe("application/json");
  });

  it("throws a typed ApiError with the backend detail", async () => {
    const { api } = setup(() => jsonResponse(404, { detail: "Conversation not found" }));
    const err = await api.getConversation("nope").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({ status: 404, detail: "Conversation not found", message: "Conversation not found" });
  });

  it("keeps 409 reasons (apply / rollback refusals)", async () => {
    const { api } = setup(() => jsonResponse(409, { detail: "Plan cannot be applied", reasons: ["execution.dry_run is true", "gate closed"] }));
    const err = (await api.applyPlan("p1").catch((e: unknown) => e)) as ApiError;
    expect(err.isConflict).toBe(true);
    expect(err.reasons).toEqual(["execution.dry_run is true", "gate closed"]);
  });

  it("flattens FastAPI validation errors", async () => {
    const { api } = setup(() =>
      jsonResponse(422, { detail: [{ loc: ["body", "classification", "auto_move_threshold"], msg: "must be >= 0.9" }] }),
    );
    const err = (await api.updateSettings({ classification: { auto_move_threshold: 0.5 } }).catch((e: unknown) => e)) as ApiError;
    expect(err.status).toBe(422);
    expect(err.detail).toBe("classification.auto_move_threshold: must be >= 0.9");
  });

  it("calls onUnauthorized on 401, except for the login request and the session check", async () => {
    const { api, onUnauthorized } = setup(() => jsonResponse(401, { detail: "Not authenticated" }));
    await expect(api.stats()).rejects.toMatchObject({ status: 401 });
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    await expect(api.login("admin", "bad")).rejects.toMatchObject({ status: 401 });
    await expect(api.me()).rejects.toMatchObject({ status: 401 });
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it("maps network failures to status 0 with a helpful message", async () => {
    const { api } = setup(() => {
      throw new TypeError("Failed to fetch");
    });
    const err = (await api.status().catch((e: unknown) => e)) as ApiError;
    expect(err.status).toBe(0);
    expect(errorMessage(err)).toMatch(/Cannot reach the server/);
  });

  it("handles non-JSON error bodies", async () => {
    const { api } = setup(() => new Response("Bad gateway", { status: 502, headers: { "content-type": "text/plain" } }));
    await expect(api.status()).rejects.toMatchObject({ status: 502, detail: "Bad gateway" });
  });

  it("downloads plan exports with the server's filename", async () => {
    const { api, calls } = setup(
      () =>
        new Response("# plan", {
          status: 200,
          headers: { "content-type": "text/markdown", "content-disposition": 'attachment; filename="plan-p1.md"' },
        }),
    );
    const f = await api.exportPlan("p1", "md");
    expect(calls[0]?.url).toBe("/api/plans/p1/export?format=md");
    expect(f.filename).toBe("plan-p1.md");
    expect(await f.blob.text()).toBe("# plan");
  });

  it("calls the live sync routes with the CSRF header and the auth mode", async () => {
    const { api, calls } = setup((url) => (url.endsWith("/status") ? jsonResponse(200, { enabled: false }) : jsonResponse(202, { job_id: "job-7" })));
    await api.liveSyncStatus();
    expect(calls[0]?.url).toBe("/api/chatgpt/status");
    expect(calls[0]?.init.method).toBe("GET");

    await expect(api.startLiveSync()).resolves.toEqual({ job_id: "job-7" });
    expect(calls[1]?.url).toBe("/api/chatgpt/sync");
    expect(calls[1]?.init.method).toBe("POST");
    expect(JSON.parse(String(calls[1]?.init.body))).toEqual({});
    expect((calls[1]?.init.headers as Record<string, string>)["X-Requested-With"]).toBe("organizer");

    await api.startLiveSyncProbe("session_context");
    expect(calls[2]?.url).toBe("/api/chatgpt/probe");
    expect(JSON.parse(String(calls[2]?.init.body))).toEqual({ auth_mode: "session_context" });
    expect((calls[2]?.init.headers as Record<string, string>)["X-Requested-With"]).toBe("organizer");
  });

  it("keeps Retry-After on a cooldown 429 and the detail on a 409", async () => {
    const { api } = setup((url) =>
      url.endsWith("/sync")
        ? jsonResponse(429, { detail: "ChatGPT cooldown" }, { "retry-after": "120" })
        : jsonResponse(409, { detail: "No ChatGPT credential is provisioned for session_context" }),
    );
    const cooldown = (await api.startLiveSync().catch((e: unknown) => e)) as ApiError;
    expect(cooldown).toMatchObject({ status: 429, detail: "ChatGPT cooldown", retryAfter: "120" });
    const conflict = (await api.startLiveSyncProbe("session_context").catch((e: unknown) => e)) as ApiError;
    expect(conflict).toMatchObject({ status: 409, retryAfter: null });
    expect(errorMessage(conflict)).toMatch(/No ChatGPT credential/);
  });

  it("uploads with XHR progress and parses the job id", async () => {
    const progress: number[] = [];
    const sent: { url?: string; body?: unknown } = {};
    class FakeXhr {
      status = 0;
      responseText = "";
      upload: { onprogress: ((e: ProgressEvent) => void) | null } = { onprogress: null };
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      onabort: (() => void) | null = null;
      open(_m: string, url: string) {
        sent.url = url;
      }
      setRequestHeader() {}
      abort() {
        this.onabort?.();
      }
      send(body: unknown) {
        sent.body = body;
        this.upload.onprogress?.({ lengthComputable: true, loaded: 50, total: 100 } as ProgressEvent);
        this.status = 202;
        this.responseText = JSON.stringify({ job_id: "job-9" });
        this.onload?.();
      }
    }
    const api = createHttpApi({ createXhr: () => new FakeXhr() as unknown as XMLHttpRequest, onUnauthorized: vi.fn() });
    const res = await api.uploadImport(new File(["{}"], "export.zip"), { onProgress: (p) => progress.push(p) });
    expect(res).toEqual({ job_id: "job-9" });
    expect(sent.url).toBe("/api/imports");
    expect(sent.body).toBeInstanceOf(FormData);
    expect(progress).toEqual([0.5, 1]);
  });
});

describe("helpers", () => {
  it("builds query strings without empty values", () => {
    expect(buildQuery({ a: 1, b: undefined, c: "", d: null, e: false })).toBe("?a=1&e=false");
    expect(buildQuery(undefined)).toBe("");
  });

  it("parses content-disposition", () => {
    expect(filenameFromDisposition("attachment; filename*=UTF-8''plan%20%D7%90.csv", "x")).toBe("plan א.csv");
    expect(filenameFromDisposition(null, "fallback.json")).toBe("fallback.json");
  });

  it("parses Retry-After as delta seconds or an HTTP-date", () => {
    const now = Date.parse("2026-12-03T10:00:00Z");
    expect(parseRetryAfter("90", now)).toBe("2026-12-03T10:01:30.000Z");
    expect(parseRetryAfter("Thu, 03 Dec 2026 10:15:00 GMT", now)).toBe("2026-12-03T10:15:00.000Z");
    expect(parseRetryAfter("soon", now)).toBeNull();
    expect(parseRetryAfter(null, now)).toBeNull();
  });

  it("parses nested error details", () => {
    expect(parseErrorBody(409, { detail: { detail: "conflict", reasons: ["a"] } })).toEqual({ detail: "conflict", reasons: ["a"] });
    expect(parseErrorBody(500, null).detail).toBe("Request failed (HTTP 500)");
  });
});
