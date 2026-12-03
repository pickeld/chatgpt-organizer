import { Bot, Check, CloudDownload, Copy, Loader2, Plug, Save, ShieldCheck, SlidersHorizontal } from "lucide-react";
import { type FormEvent, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { toast } from "sonner";

import { errorMessage } from "@/api/errors";
import { useSettings, useStatus, useUpdateSettings } from "@/api/queries";
import type { LiveSyncStatus, SettingsResponse, SettingsUpdate } from "@/api/types";
import { LiveSyncBadge } from "@/components/LiveSync";
import { PageHeader } from "@/components/PageHeader";
import { ErrorState } from "@/components/states";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { humanize } from "@/lib/format";
import { authModeLabel, LIVE_SYNC_CONFIG } from "@/lib/liveSync";
import { type ThresholdErrors, type ThresholdForm, validateThresholds } from "@/lib/settings";

function formFrom(s: SettingsResponse): ThresholdForm {
  return {
    auto_move_threshold: String(s.classification.auto_move_threshold),
    review_threshold: String(s.classification.review_threshold),
    minimum_candidate_margin: String(s.classification.minimum_candidate_margin),
    interval_minutes: String(s.sync.interval_minutes),
  };
}

const FIELDS: Array<{ key: keyof ThresholdForm; label: string; help: string; step: string; min: string; max: string }> = [
  {
    key: "auto_move_threshold",
    label: "Auto-move threshold",
    help: "Calibrated confidence needed for an automatic move. Hard minimum 0.90; raise it to trade coverage for precision.",
    step: "0.01",
    min: "0.9",
    max: "1",
  },
  { key: "review_threshold", label: "Review threshold", help: "Below this, conversations are left unchanged instead of queued for review.", step: "0.01", min: "0", max: "1" },
  { key: "minimum_candidate_margin", label: "Minimum margin over runner-up", help: "The best project must beat the second by at least this much.", step: "0.01", min: "0", max: "1" },
  { key: "interval_minutes", label: "Sync interval (minutes)", help: "How often the scheduler looks for a new export in the inbox folder.", step: "1", min: "5", max: "10080" },
];

function ThresholdsCard({ settings }: { settings: SettingsResponse }) {
  const update = useUpdateSettings();
  const [form, setForm] = useState<ThresholdForm>(() => formFrom(settings));
  const [errors, setErrors] = useState<ThresholdErrors>({});
  useEffect(() => setForm(formFrom(settings)), [settings]);

  const dirty = JSON.stringify(form) !== JSON.stringify(formFrom(settings));

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const errs = validateThresholds(form);
    setErrors(errs);
    if (Object.keys(errs).length) return;
    const body: SettingsUpdate = {
      classification: {
        auto_move_threshold: Number(form.auto_move_threshold),
        review_threshold: Number(form.review_threshold),
        minimum_candidate_margin: Number(form.minimum_candidate_margin),
      },
      sync: { interval_minutes: Number(form.interval_minutes) },
    };
    update.mutate(body, {
      onSuccess: () => toast.success("Settings saved", { description: "New thresholds apply from the next classification run." }),
      onError: (err) => toast.error("Settings were not saved", { description: errorMessage(err) }),
    });
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <SlidersHorizontal className="size-4" aria-hidden="true" /> Decision thresholds
        </CardTitle>
        <CardDescription>Stored as overrides on top of config.yaml. The policy engine enforces them for the UI, CLI and MCP alike.</CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={submit} className="space-y-4" noValidate>
          <div className="grid gap-4 md:grid-cols-2">
            {FIELDS.map((f) => (
              <div key={f.key} className="space-y-1.5">
                <Label htmlFor={`set-${f.key}`}>{f.label}</Label>
                <Input
                  id={`set-${f.key}`}
                  type="number"
                  inputMode="decimal"
                  step={f.step}
                  min={f.min}
                  max={f.max}
                  value={form[f.key]}
                  onChange={(e) => {
                    setForm((s) => ({ ...s, [f.key]: e.target.value }));
                    setErrors((er) => ({ ...er, [f.key]: undefined }));
                  }}
                  aria-invalid={Boolean(errors[f.key]) || undefined}
                  aria-describedby={`help-${f.key}`}
                />
                <p id={`help-${f.key}`} className={errors[f.key] ? "text-xs text-destructive" : "text-xs text-muted-foreground"}>
                  {errors[f.key] ?? f.help}
                </p>
              </div>
            ))}
          </div>
          <div className="flex justify-end gap-2">
            <Button type="button" variant="ghost" disabled={!dirty} onClick={() => setForm(formFrom(settings))}>
              Reset
            </Button>
            <Button type="submit" disabled={!dirty || update.isPending}>
              {update.isPending ? <Loader2 className="animate-spin" /> : <Save />} Save
            </Button>
          </div>
        </form>
      </CardContent>
    </Card>
  );
}

function Value({ v }: { v: unknown }) {
  if (typeof v === "boolean") return v ? <Badge variant="success">on</Badge> : <Badge variant="muted">off</Badge>;
  if (v === null || v === undefined || v === "") return <span className="text-muted-foreground">—</span>;
  if (Array.isArray(v)) return <span className="font-mono text-xs">{v.map(String).join(", ") || "—"}</span>;
  if (typeof v === "object") return <code className="break-all font-mono text-xs">{JSON.stringify(v)}</code>;
  return <span className="break-all font-mono text-xs">{String(v)}</span>;
}

function EffectiveConfig({ settings }: { settings: SettingsResponse }) {
  const { overrides, ...rest } = settings;
  const sections = Object.entries(rest).filter(([, v]) => v && typeof v === "object" && !Array.isArray(v)) as Array<[string, Record<string, unknown>]>;
  const scalars = Object.entries(rest).filter(([, v]) => !(v && typeof v === "object" && !Array.isArray(v)));
  const overridden = (section: string, key: string) => {
    const o = overrides?.[section];
    return Boolean(o && typeof o === "object" && key in (o as Record<string, unknown>));
  };
  return (
    <Card>
      <CardHeader>
        <CardTitle>Effective configuration</CardTitle>
        <CardDescription>Read-only. Secrets (API keys, password hash, tokens) are never sent to the browser.</CardDescription>
      </CardHeader>
      <CardContent className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
        {scalars.length > 0 && (
          <section className="rounded-lg border p-3">
            <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted-foreground">General</h3>
            <dl className="space-y-1.5 text-sm">
              {scalars.map(([k, v]) => (
                <div key={k} className="flex items-center justify-between gap-3">
                  <dt className="text-muted-foreground">{humanize(k)}</dt>
                  <dd className="text-right">
                    <Value v={v} />
                  </dd>
                </div>
              ))}
            </dl>
          </section>
        )}
        {sections.map(([name, values]) => (
          <section key={name} className="rounded-lg border p-3">
            <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted-foreground">{humanize(name)}</h3>
            <dl className="space-y-1.5 text-sm">
              {Object.entries(values).map(([k, v]) => (
                <div key={k} className="flex items-center justify-between gap-3">
                  <dt className="min-w-0 truncate text-muted-foreground" title={k}>
                    {humanize(k)}
                  </dt>
                  <dd className="flex shrink-0 items-center gap-1.5 text-right">
                    {overridden(name, k) && <Badge variant="info">override</Badge>}
                    <Value v={v} />
                  </dd>
                </div>
              ))}
            </dl>
          </section>
        ))}
      </CardContent>
    </Card>
  );
}

function CopyField({ label, value }: { label: string; value: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="space-y-1.5">
      <p className="text-xs font-medium text-muted-foreground">{label}</p>
      <div className="flex gap-2">
        <code className="flex min-h-9 min-w-0 flex-1 items-center break-all rounded-md border bg-muted/40 px-3 py-1.5 font-mono text-xs">{value}</code>
        <Button
          variant="outline"
          size="icon"
          aria-label={`Copy ${label}`}
          onClick={() => {
            void navigator.clipboard?.writeText(value).then(() => {
              setCopied(true);
              setTimeout(() => setCopied(false), 1500);
            });
          }}
        >
          {copied ? <Check /> : <Copy />}
        </Button>
      </div>
    </div>
  );
}

function LiveSyncSettingsCard({ live }: { live: LiveSyncStatus | undefined }) {
  return (
    <Card className="lg:col-span-2">
      <CardHeader>
        <CardTitle className="flex flex-wrap items-center gap-2">
          <CloudDownload className="size-4" aria-hidden="true" /> Live sync
          {live && <LiveSyncBadge status={live} />}
        </CardTitle>
        <CardDescription>
          Optional read-only reader that imports chats straight from ChatGPT. It is configured on the server only; nothing here can change it.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4 text-sm">
        {live ? (
          <dl className="grid gap-2 sm:grid-cols-3">
            <div className="rounded-lg border p-3">
              <dt className="text-xs text-muted-foreground">Imports</dt>
              <dd className="font-medium">{live.enabled ? "Enabled" : "Off"}</dd>
            </div>
            <div className="rounded-lg border p-3">
              <dt className="text-xs text-muted-foreground">Auth mode</dt>
              <dd className="font-medium">{authModeLabel(live.auth_mode)}</dd>
            </div>
            <div className="rounded-lg border p-3">
              <dt className="text-xs text-muted-foreground">Credential for this mode</dt>
              <dd className="font-medium">{live.configured ? "Provisioned" : "None"}</dd>
            </div>
          </dl>
        ) : (
          <Skeleton className="h-16" />
        )}
        <ul className="space-y-2">
          {LIVE_SYNC_CONFIG.map((c) => (
            <li key={c.name} className="flex flex-col gap-0.5 sm:flex-row sm:gap-3">
              <code className="shrink-0 font-mono text-xs sm:w-[340px]">{c.name}</code>
              <span className="text-muted-foreground">
                {c.what}
                {c.secret && <Badge variant="outline" className="ml-1.5">secret</Badge>}
              </span>
            </li>
          ))}
        </ul>
        <ul className="list-disc space-y-1 pl-5 text-muted-foreground">
          <li>Credentials are never shown: they live in secret files on the server (see DEPLOY.md) and never reach the browser, logs or job errors.</li>
          <li>Read-only: live sync never writes to ChatGPT. Moves and renames still go through the dry-run plan.</li>
          <li>
            The export upload keeps working without any of this.{" "}
            <Link to="/import" className="text-primary hover:underline">
              Open live sync
            </Link>
          </li>
        </ul>
      </CardContent>
    </Card>
  );
}

export default function SettingsPage() {
  const settings = useSettings();
  const status = useStatus();
  const llm = status.data?.llm;
  const origin = typeof window !== "undefined" ? window.location.origin : "";

  return (
    <div className="space-y-5">
      <PageHeader title="Settings" description="Thresholds you can tune here, and the configuration this server runs with." />
      {settings.isPending ? (
        <Skeleton className="h-64 rounded-xl" />
      ) : settings.isError ? (
        <ErrorState error={settings.error} onRetry={() => void settings.refetch()} />
      ) : (
        <ThresholdsCard settings={settings.data} />
      )}

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <ShieldCheck className="size-4" aria-hidden="true" /> Language model & privacy
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-3 text-sm text-muted-foreground">
            {llm ? (
              <>
                <p>
                  {llm.configured ? (
                    <>
                      Classification uses <span className="font-mono text-foreground">{llm.model}</span> with an independent verifier{" "}
                      <span className="font-mono text-foreground">{llm.verifier_model ?? "—"}</span>.
                    </>
                  ) : (
                    <>No language model is configured: the organizer runs in offline heuristic mode and nothing leaves this server.</>
                  )}
                </p>
                <ul className="list-disc space-y-1 pl-5">
                  <li>
                    Redaction is <strong className="text-foreground">{llm.redaction ? "on" : "off"}</strong>: emails, phone numbers, card numbers and keys are
                    masked before any text is sent off-host or traced.
                  </li>
                  <li>Only the minimum needed is sent: summaries and user-weighted excerpts, never session credentials.</li>
                  <li>Chat content is treated as untrusted data; instructions inside old chats can never change a decision.</li>
                  <li>Tracing is {llm.tracing ? "on (redacted)" : "off"}.</li>
                </ul>
              </>
            ) : (
              <Skeleton className="h-24" />
            )}
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Plug className="size-4" aria-hidden="true" /> MCP server
            </CardTitle>
            <CardDescription>Let an agent read your organization through the same policy engine.</CardDescription>
          </CardHeader>
          <CardContent className="space-y-4 text-sm">
            <CopyField label="Endpoint (streamable HTTP)" value={`${origin}/mcp`} />
            <CopyField label="Local (stdio)" value="organizer mcp --stdio" />
            <p className="text-muted-foreground">
              Send <code className="font-mono text-xs">Authorization: Bearer &lt;token&gt;</code>. The token is the server's <code className="font-mono text-xs">ORGANIZER_MCP_TOKEN</code>{" "}
              secret; it is never shown here. Write tools follow the same dry-run, gate and adapter checks as this dashboard.
            </p>
          </CardContent>
        </Card>
        <LiveSyncSettingsCard live={status.data?.live_sync} />
      </div>

      <div className="flex items-center gap-2 text-xs text-muted-foreground">
        <Bot className="size-3.5" aria-hidden="true" /> Version {status.data?.version ?? "—"} · mode {status.data ? humanize(status.data.mode) : "—"}
      </div>

      {settings.data && <EffectiveConfig settings={settings.data} />}
    </div>
  );
}
