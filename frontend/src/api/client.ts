/**
 * Real HTTP client for the organizer backend (docs/API.md).
 *
 * - `fetch` with `credentials: "same-origin"` (the session is an HttpOnly cookie).
 * - Every failure becomes a typed `ApiError` (network failures use status 0).
 * - A 401 calls `onUnauthorized` (default: go to /login), except on `/auth/login` (wrong credentials) and
 *   `/auth/me` (the session check; the router's auth gate redirects without a page reload).
 */
import type { Api, DownloadedFile, UploadProgress } from "./api";
import { ApiError, parseErrorBody } from "./errors";
import type { ConversationQuery, JobRef, PlanExportFormat } from "./types";

type Query = Record<string, string | number | boolean | undefined | null>;

const NO_REDIRECT_ON_401 = new Set(["/auth/login", "/auth/me"]);

export interface HttpApiOptions {
  /** Prefix for every route. Default `/api`. */
  baseUrl?: string;
  fetch?: typeof fetch;
  /** Called on 401 from any route except the login request and the session check. */
  onUnauthorized?: () => void;
  /** Factory for upload requests (XHR gives upload progress; injectable for tests). */
  createXhr?: () => XMLHttpRequest;
}

/** Default 401 handler: full navigation to the login page, remembering where the user was. */
export function redirectToLogin(): void {
  const { pathname, search } = window.location;
  if (pathname === "/login") return;
  const next = encodeURIComponent(pathname + search);
  window.location.assign(`/login?next=${next}`);
}

export function buildQuery(q: Query | undefined): string {
  if (!q) return "";
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(q)) {
    if (v === undefined || v === null || v === "") continue;
    params.set(k, String(v));
  }
  const s = params.toString();
  return s ? `?${s}` : "";
}

/** File name from a Content-Disposition header (`filename*=` wins over `filename=`). */
export function filenameFromDisposition(header: string | null, fallback: string): string {
  if (!header) return fallback;
  const star = /filename\*\s*=\s*(?:UTF-8'')?([^;]+)/i.exec(header);
  if (star?.[1]) {
    try {
      return decodeURIComponent(star[1].trim().replace(/^"|"$/g, ""));
    } catch {
      /* fall through */
    }
  }
  const plain = /filename\s*=\s*"?([^";]+)"?/i.exec(header);
  return plain?.[1]?.trim() || fallback;
}

async function readBody(res: Response): Promise<unknown> {
  const text = await res.text();
  if (!text) return null;
  const type = res.headers.get("content-type") ?? "";
  if (type.includes("json")) {
    try {
      return JSON.parse(text) as unknown;
    } catch {
      return text;
    }
  }
  return text;
}

export function createHttpApi(options: HttpApiOptions = {}): Api {
  const base = (options.baseUrl ?? "/api").replace(/\/$/, "");
  const doFetch = options.fetch ?? ((input: RequestInfo | URL, init?: RequestInit) => globalThis.fetch(input, init));
  const onUnauthorized = options.onUnauthorized ?? redirectToLogin;
  const createXhr = options.createXhr ?? (() => new XMLHttpRequest());

  function fail(path: string, status: number, body: unknown, retryAfter: string | null = null): never {
    if (status === 401 && !NO_REDIRECT_ON_401.has(path)) onUnauthorized();
    const { detail, reasons } = parseErrorBody(status, body);
    throw new ApiError(status, detail, { reasons, body, retryAfter });
  }

  async function send(path: string, init: RequestInit = {}, query?: Query): Promise<Response> {
    const url = `${base}${path}${buildQuery(query)}`;
    let res: Response;
    try {
      res = await doFetch(url, {
        credentials: "same-origin",
        ...init,
        // The backend's CSRF check: every state-changing request carries this header (docs/API.md).
        headers: { Accept: "application/json", "X-Requested-With": "organizer", ...(init.headers ?? {}) },
      });
    } catch (e) {
      if (e instanceof DOMException && e.name === "AbortError") throw e;
      throw new ApiError(0, "Network error", { body: e });
    }
    if (!res.ok) fail(path, res.status, await readBody(res), res.headers.get("retry-after"));
    return res;
  }

  async function request<T>(method: string, path: string, opts: { query?: Query; body?: unknown } = {}): Promise<T> {
    const init: RequestInit = { method };
    if (opts.body !== undefined) {
      if (opts.body instanceof FormData) {
        init.body = opts.body;
      } else {
        init.body = JSON.stringify(opts.body);
        init.headers = { "Content-Type": "application/json" };
      }
    }
    const res = await send(path, init, opts.query);
    return (await readBody(res)) as T;
  }

  const get = <T>(path: string, query?: Query) => request<T>("GET", path, { query });
  const post = <T>(path: string, body?: unknown, query?: Query) => request<T>("POST", path, { body: body ?? {}, query });

  function upload(path: string, file: File, query: Query | undefined, onProgress?: UploadProgress, signal?: AbortSignal): Promise<unknown> {
    return new Promise((resolve, reject) => {
      const xhr = createXhr();
      xhr.open("POST", `${base}${path}${buildQuery(query)}`);
      xhr.setRequestHeader("Accept", "application/json");
      xhr.setRequestHeader("X-Requested-With", "organizer");
      xhr.upload.onprogress = (ev: ProgressEvent) => {
        if (ev.lengthComputable && onProgress) onProgress(ev.loaded / ev.total);
      };
      xhr.onload = () => {
        let body: unknown = xhr.responseText;
        try {
          body = xhr.responseText ? (JSON.parse(xhr.responseText) as unknown) : null;
        } catch {
          /* keep text */
        }
        if (xhr.status >= 200 && xhr.status < 300) {
          onProgress?.(1);
          resolve(body);
          return;
        }
        try {
          fail(path, xhr.status, body);
        } catch (e) {
          reject(e);
        }
      };
      xhr.onerror = () => reject(new ApiError(0, "Network error during upload"));
      xhr.onabort = () => reject(new DOMException("Upload cancelled", "AbortError"));
      signal?.addEventListener("abort", () => xhr.abort(), { once: true });
      const form = new FormData();
      form.append("file", file, file.name);
      xhr.send(form);
    });
  }

  return {
    login: (username, password) => post("/auth/login", { username, password }),
    logout: () => post("/auth/logout"),
    me: () => get("/auth/me"),
    status: () => get("/status"),
    stats: () => get("/stats"),

    uploadImport: async (file, opts = {}) =>
      (await upload("/imports", file, opts.pipeline === false ? { pipeline: false } : undefined, opts.onProgress, opts.signal)) as JobRef,
    listImports: () => get("/imports"),
    submitProjectMetadata: (entries) => post("/projects/metadata", entries),
    runPipeline: (req = {}) => post("/pipeline/run", req),
    listJobs: (limit) => get("/jobs", { limit }),
    getJob: (id) => get(`/jobs/${encodeURIComponent(id)}`),

    liveSyncStatus: () => get("/chatgpt/status"),
    startLiveSync: () => post("/chatgpt/sync", {}),
    startLiveSyncProbe: (authMode) => post("/chatgpt/probe", { auth_mode: authMode }),

    listProjects: () => get("/projects"),
    getProject: (id) => get(`/projects/${encodeURIComponent(id)}`),
    patchProject: (id, patch) => request("PATCH", `/projects/${encodeURIComponent(id)}`, { body: patch }),

    listConversations: (q: ConversationQuery = {}) => get("/conversations", { ...q }),
    getConversation: (id) => get(`/conversations/${encodeURIComponent(id)}`),
    search: (q, limit = 20) => get("/search", { q, limit }),

    listNames: () => get("/names"),
    decideName: (projectId, action, name) =>
      post(`/names/${encodeURIComponent(projectId)}/decision`, name ? { action, name } : { action }),
    listOverlaps: () => get("/overlaps"),
    listReview: (limit = 50, offset = 0) => get("/review", { limit, offset }),
    submitReview: (conversationId, req) => post(`/review/${encodeURIComponent(conversationId)}`, req),

    createPlan: () => post("/plans", {}),
    listPlans: () => get("/plans"),
    getPlan: (id) => get(`/plans/${encodeURIComponent(id)}`),
    markPlanItem: (planId, itemId, status) =>
      post(`/plans/${encodeURIComponent(planId)}/items/${encodeURIComponent(itemId)}/mark`, { status }),
    exportPlan: async (planId: string, format: PlanExportFormat): Promise<DownloadedFile> => {
      const res = await send(`/plans/${encodeURIComponent(planId)}/export`, { method: "GET" }, { format });
      const blob = await res.blob();
      const filename = filenameFromDisposition(res.headers.get("content-disposition"), `plan-${planId}.${format}`);
      return { blob, filename };
    },
    applyPlan: (planId) => post(`/plans/${encodeURIComponent(planId)}/apply`, {}),
    listOperations: (limit = 50, offset = 0) => get("/operations", { limit, offset }),
    rollbackOperation: (id) => post(`/operations/${encodeURIComponent(id)}/rollback`, {}),
    listAudit: (q = {}) => get("/audit", { ...q }),

    getCalibration: () => get("/calibration"),
    runCalibration: (dataset = "default") => post("/calibration/run", { dataset }),
    importLabels: async (file) => {
      const form = new FormData();
      form.append("file", file, file.name);
      return request("POST", "/labels/import", { body: form });
    },

    getSettings: () => get("/settings"),
    updateSettings: (update) => request("PUT", "/settings", { body: update }),
  };
}
