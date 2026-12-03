# Frontend: ChatGPT Organizer dashboard

React 18 + TypeScript (strict) + Vite, Tailwind CSS 3 with shadcn/ui-style components (Radix primitives,
class-variance-authority, tailwind-merge, lucide icons), TanStack Query, React Router, Recharts, sonner and cmdk.
Fonts (Inter, Heebo for Hebrew) are bundled: the app makes no requests outside its own origin.

![Overview](../docs/screenshots/overview-light.png)

## Run

```bash
npm ci
npm run dev        # http://localhost:5173, proxies /api and /mcp to http://127.0.0.1:8000
npm run dev:mock   # no backend needed: in-memory mock with synthetic Hebrew/English data
npm run build      # -> dist/ (served by the backend at /)
npm run typecheck && npm run lint && npm test
```

`ORGANIZER_BACKEND_URL` overrides the proxy target. In mock mode any username/password signs in (except the
password `wrong`, which shows the 401 error state), and `?mock_live_sync=<state>` previews a live sync state:
`off`, `off_configured`, `never_run`, `succeeded`, `partial` (default), `token_expired`, `blocked_cloudflare`,
`rate_limited`, `rate_limited_partial` (stopped on a 429 after batches landed), `running_scheduled` (an hourly sync is
already importing batches) or `running_cli` (an `organizer sync` from the command line is, with no job). A mock sync
imports 8 conversation details in batches of 3, so new conversations appear in the lists before the run ends.

## Layout

| Path | What |
|---|---|
| `src/api/types.ts` | Types for every shape in [docs/API.md](../docs/API.md) (enums mirror `backend/organizer/models.py`; `tests/test_frontend_contract.py` checks they match). |
| `src/api/api.ts` | The `Api` interface the UI uses. |
| `src/api/client.ts` | HTTP implementation: `fetch` with `credentials: "same-origin"`, typed `ApiError` (status, `detail`, 409 `reasons`), redirect to `/login` on 401, XHR upload with progress. |
| `src/api/mock.ts`, `mock-data.ts` | Stateful in-memory implementation with synthetic data (review decisions create labels and plan items, `/stats` is computed from the data). Only bundled when `VITE_MOCK=1`. |
| `src/api/queries.ts` | TanStack Query hooks and query keys. |
| `src/components/ui/` | shadcn-style primitives. |
| `src/components/` | App components: `Text` (bidi-isolated user content), badges, charts, classification details, message thread, layout. |
| `src/pages/` | One file per route (lazy-loaded). |
| `src/lib/` | Formatting, histogram binning, theme, validation, link safety. |

## Conventions

- **User content is bidi-isolated.** Titles, messages, summaries, project names and topics render through `<Text>`
  (`<bdi dir="auto">` or a block with `dir="auto"`), so Hebrew, English and mixed text get their own direction inside
  the LTR UI. Message bubbles align by role; their text direction follows the content.
- **Unknown is not zero.** Missing counts render as "—". Raw scores are labelled "raw, uncalibrated" (and drawn
  striped) until a calibrator is active.
- **Dry-run vs live is always visible**: an amber banner and badge in dry-run, red in live. Every disabled feature says
  why (calibration gate reasons, write adapter reason, offline heuristic mode).
- **Untrusted links.** Only `chatgpt.com` deep links are rendered as "Open in ChatGPT"; post-login redirects accept
  same-app paths only.

## Review queue shortcuts

`j`/`k` or arrows move, `Enter`/`a` accept, `1`–`5` choose a candidate, `n` no match, `s` skip, `u` undo the last
decision (decisions are sent after a 4-second undo window, or immediately when the next one is made), `?` help.
