import { useQueryClient } from "@tanstack/react-query";
import {
  Check,
  CheckCircle2,
  Download,
  ExternalLink,
  FileArchive,
  Link2,
  Loader2,
  Mail,
  Settings2,
  Tag,
  UploadCloud,
  X,
} from "lucide-react";
import { type DragEvent, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import { useApi } from "@/api/context";
import { errorMessage } from "@/api/errors";
import { isJobActive, qk, useImports, useJob, useProjects, useSubmitMetadata } from "@/api/queries";
import type { Job, ProjectMetadataEntry, ProjectRow, SharingStatus } from "@/api/types";
import { SharingBadge } from "@/components/badges";
import { JobStatusIcon } from "@/components/JobProgress";
import { LiveSyncSection } from "@/components/LiveSync";
import { PageHeader, Section } from "@/components/PageHeader";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/states";
import { Text } from "@/components/Text";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Progress } from "@/components/ui/progress";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { fmtBytes, fmtCount, fmtDateTime, fmtRelative, humanize, shortId } from "@/lib/format";
import { JOB_STAGE_LABELS, stageLabel } from "@/lib/labels";
import { parseProjectUrl } from "@/lib/links";
import { cn } from "@/lib/utils";

const STEPS = [
  { id: 1, title: "Get the export" },
  { id: 2, title: "Upload" },
  { id: 3, title: "Processing" },
  { id: 4, title: "Name projects" },
] as const;

type StepId = (typeof STEPS)[number]["id"];

const IMPORT_STAGES = ["upload", "parse", "import", "analyze", "embed", "profile", "name", "overlap", "classify", "plan"];

function Stepper({ step, onStep, done }: { step: StepId; onStep: (s: StepId) => void; done: Set<StepId> }) {
  return (
    <ol className="grid grid-cols-2 gap-2 sm:grid-cols-4" aria-label="Import steps">
      {STEPS.map((s) => {
        const active = s.id === step;
        const complete = done.has(s.id);
        return (
          <li key={s.id}>
            <button
              type="button"
              onClick={() => onStep(s.id)}
              aria-current={active ? "step" : undefined}
              className={cn(
                "flex w-full items-center gap-2.5 rounded-lg border px-3 py-2.5 text-start text-sm transition-colors",
                active ? "border-primary/50 bg-primary/5" : "hover:bg-accent",
              )}
            >
              <span
                className={cn(
                  "flex size-6 shrink-0 items-center justify-center rounded-full border text-xs font-semibold",
                  complete ? "border-success bg-success text-success-foreground" : active ? "border-primary text-primary" : "text-muted-foreground",
                )}
              >
                {complete ? <Check className="size-3.5" /> : s.id}
              </span>
              <span className={cn("truncate", active ? "font-medium" : "text-muted-foreground")}>{s.title}</span>
            </button>
          </li>
        );
      })}
    </ol>
  );
}

function ExportInstructions({ onNext }: { onNext: () => void }) {
  const items = [
    { icon: <Settings2 />, title: "Request the export", body: "In ChatGPT open Settings → Data controls → Export data, then confirm. Any plan works." },
    { icon: <Mail />, title: "Wait for the email", body: "OpenAI emails you a download link, usually within minutes (large histories take longer). The link expires after 24 hours." },
    { icon: <Download />, title: "Download the zip", body: "Save the .zip file. Do not unpack it: upload it as is. A single conversations.json also works." },
  ];
  return (
    <Card>
      <CardHeader>
        <CardTitle>1 · Get your ChatGPT export</CardTitle>
        <CardDescription>
          The official export needs no account credential: uploading it never logs into your account. Live sync (below) is optional and is the
          only path that uses a ChatGPT credential, which the server owner provisions.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-5">
        <ol className="grid gap-3 md:grid-cols-3">
          {items.map((it, i) => (
            <li key={it.title} className="rounded-lg border bg-muted/30 p-4">
              <div className="mb-2 flex items-center gap-2 text-primary [&_svg]:size-4">
                {it.icon}
                <span className="text-xs font-semibold text-muted-foreground">Step {i + 1}</span>
              </div>
              <p className="text-sm font-medium">{it.title}</p>
              <p className="mt-1 text-sm text-muted-foreground">{it.body}</p>
            </li>
          ))}
        </ol>
        <Alert variant="info">
          <Tag />
          <div>
            <AlertTitle>The export has no project names</AlertTitle>
            <AlertDescription>
              It contains project ids and which conversations belong to them, but not names, instructions or sharing status. After the
              import you can name each project (step 4); until then they show as “Unnamed” and are never renamed by guesswork.
            </AlertDescription>
          </div>
        </Alert>
        <div className="flex justify-end">
          <Button onClick={onNext}>I have the zip</Button>
        </div>
      </CardContent>
    </Card>
  );
}

function UploadStep({ onUploaded }: { onUploaded: (jobId: string) => void }) {
  const api = useApi();
  const inputRef = useRef<HTMLInputElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [dragging, setDragging] = useState(false);
  const [progress, setProgress] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  const pick = (f: File | undefined) => {
    setError(null);
    if (!f) return;
    if (!/\.(zip|json)$/i.test(f.name)) {
      setError("Choose the export .zip (or a conversations JSON file).");
      return;
    }
    setFile(f);
  };

  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    setDragging(false);
    pick(e.dataTransfer.files[0]);
  };

  const upload = async () => {
    if (!file) return;
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    setProgress(0);
    setError(null);
    try {
      const { job_id } = await api.uploadImport(file, { onProgress: setProgress, signal: ctrl.signal });
      toast.success("Upload complete", { description: "Import and analysis are running." });
      onUploaded(job_id);
      setFile(null);
    } catch (e) {
      if (e instanceof DOMException && e.name === "AbortError") setError("Upload cancelled.");
      else setError(errorMessage(e));
    } finally {
      setProgress(null);
      abortRef.current = null;
    }
  };

  const uploading = progress !== null;

  return (
    <Card>
      <CardHeader>
        <CardTitle>2 · Upload the export</CardTitle>
        <CardDescription>The file is stored on this server only. Re-importing the same file changes nothing.</CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <div
          onDragOver={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={onDrop}
          className={cn(
            "flex flex-col items-center justify-center gap-3 rounded-xl border-2 border-dashed px-6 py-10 text-center transition-colors",
            dragging ? "border-primary bg-primary/5" : "border-border",
          )}
        >
          <div className="flex size-12 items-center justify-center rounded-full bg-primary/10 text-primary">
            <UploadCloud className="size-6" aria-hidden="true" />
          </div>
          <div>
            <p className="font-medium">Drag the export zip here</p>
            <p className="text-sm text-muted-foreground">or</p>
          </div>
          <Button variant="outline" onClick={() => inputRef.current?.click()} disabled={uploading}>
            Choose file
          </Button>
          <input
            ref={inputRef}
            type="file"
            accept=".zip,.json,application/zip,application/json"
            className="sr-only"
            aria-label="Export file"
            onChange={(e) => {
              pick(e.target.files?.[0]);
              e.target.value = "";
            }}
          />
        </div>

        {file && (
          <div className="flex items-center gap-3 rounded-lg border p-3">
            <FileArchive className="size-5 shrink-0 text-muted-foreground" aria-hidden="true" />
            <div className="min-w-0 flex-1">
              <bdi className="block truncate text-sm font-medium">{file.name}</bdi>
              <p className="text-xs text-muted-foreground">{fmtBytes(file.size)}</p>
            </div>
            {!uploading && (
              <Button variant="ghost" size="icon-sm" aria-label="Remove file" onClick={() => setFile(null)}>
                <X />
              </Button>
            )}
          </div>
        )}

        {uploading && (
          <div className="space-y-1.5" aria-live="polite">
            <div className="flex justify-between text-xs text-muted-foreground">
              <span>Uploading…</span>
              <span className="tabular">{Math.round((progress ?? 0) * 100)}%</span>
            </div>
            <Progress value={(progress ?? 0) * 100} aria-label="Upload progress" />
          </div>
        )}

        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}

        <div className="flex justify-end gap-2">
          {uploading && (
            <Button variant="ghost" onClick={() => abortRef.current?.abort()}>
              Cancel
            </Button>
          )}
          <Button onClick={() => void upload()} disabled={!file || uploading}>
            {uploading ? <Loader2 className="animate-spin" /> : <UploadCloud />}
            Upload and import
          </Button>
        </div>
      </CardContent>
    </Card>
  );
}

function JobStep({ jobId, onDone }: { jobId: string | null; onDone: () => void }) {
  const job = useJob(jobId);
  const qc = useQueryClient();
  const j = job.data;
  const finished = j && !isJobActive(j);

  useEffect(() => {
    if (!finished) return;
    for (const key of [qk.stats, qk.projects, qk.imports, qk.status, qk.review, qk.names, qk.overlaps]) void qc.invalidateQueries({ queryKey: key });
    void qc.invalidateQueries({ queryKey: ["conversations"] });
  }, [finished, qc]);

  if (!jobId) {
    return (
      <Card>
        <CardHeader>
          <CardTitle>3 · Processing</CardTitle>
        </CardHeader>
        <CardContent>
          <p className="text-sm text-muted-foreground">Upload an export first. Progress appears here while it is imported and analysed.</p>
        </CardContent>
      </Card>
    );
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>3 · Processing</CardTitle>
        <CardDescription>Import, then the full pipeline: analysis, embeddings, profiles, names, overlaps, classification and the plan.</CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {job.isError ? (
          <ErrorState error={job.error} onRetry={() => void job.refetch()} />
        ) : !j ? (
          <Progress value={0} aria-label="Job progress" />
        ) : (
          <JobStages job={j} />
        )}
        {finished && j?.status === "succeeded" && (
          <div className="flex justify-end">
            <Button onClick={onDone}>Name your projects</Button>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

function JobStages({ job }: { job: Job }) {
  const stages = job.kind === "import" ? IMPORT_STAGES : [job.stage ?? "run"];
  const currentIdx = job.status === "succeeded" ? stages.length : Math.max(0, stages.indexOf(job.stage ?? ""));
  return (
    <div className="space-y-4">
      <div className="space-y-1.5" aria-live="polite">
        <div className="flex items-center gap-2 text-sm">
          <JobStatusIcon status={job.status} />
          <span className="font-medium">
            {job.status === "succeeded" ? "Finished" : job.status === "failed" ? "Failed" : stageLabel(job.stage)}
          </span>
          <span className="tabular ml-auto text-xs text-muted-foreground">{Math.round(job.progress * 100)}%</span>
        </div>
        <Progress
          value={job.progress * 100}
          aria-label="Job progress"
          indicatorClassName={job.status === "failed" ? "bg-destructive" : job.status === "succeeded" ? "bg-success" : undefined}
        />
        {(job.error || job.message) && <p className={cn("text-xs", job.error ? "text-destructive" : "text-muted-foreground")}>{job.error ?? job.message}</p>}
      </div>
      {job.kind === "import" && (
        <ol className="grid gap-1.5 sm:grid-cols-2">
          {stages.map((s, i) => {
            const state = i < currentIdx ? "done" : i === currentIdx && isJobActive(job) ? "active" : job.status === "failed" && i === currentIdx ? "failed" : "todo";
            return (
              <li key={s} className="flex items-center gap-2 text-sm">
                {state === "done" ? (
                  <CheckCircle2 className="size-4 text-success" aria-hidden="true" />
                ) : state === "active" ? (
                  <Loader2 className="size-4 animate-spin text-primary" aria-hidden="true" />
                ) : state === "failed" ? (
                  <X className="size-4 text-destructive" aria-hidden="true" />
                ) : (
                  <span className="size-4 rounded-full border" aria-hidden="true" />
                )}
                <span className={cn(state === "todo" && "text-muted-foreground")}>{JOB_STAGE_LABELS[s] ?? humanize(s)}</span>
                <span className="sr-only">({state})</span>
              </li>
            );
          })}
        </ol>
      )}
    </div>
  );
}

interface Draft {
  name: string;
  url: string;
  sharing: SharingStatus;
}

function NameProjectsStep() {
  const projects = useProjects();
  const submit = useSubmitMetadata();
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [errors, setErrors] = useState<string[]>([]);

  const todo = useMemo(
    () => (projects.data ?? []).filter((p) => !p.name_known || p.sharing_status === "unknown").sort((a, b) => Number(a.name_known) - Number(b.name_known)),
    [projects.data],
  );

  const draftFor = (p: ProjectRow): Draft => drafts[p.id] ?? { name: "", url: "", sharing: p.sharing_status };
  const update = (id: string, patch: Partial<Draft>, p: ProjectRow) => setDrafts((d) => ({ ...d, [id]: { ...draftFor(p), ...patch } }));

  const urlProblems = todo.filter((p) => {
    const u = draftFor(p).url.trim();
    return u && parseProjectUrl(u) !== p.id;
  });

  const entries: ProjectMetadataEntry[] = todo.flatMap((p) => {
    const d = draftFor(p);
    const e: ProjectMetadataEntry = { id: p.id };
    let changed = false;
    if (d.name.trim()) {
      e.name = d.name.trim();
      changed = true;
    }
    if (d.url.trim() && parseProjectUrl(d.url) === p.id) {
      e.url = d.url.trim();
      changed = true;
    }
    if (d.sharing !== p.sharing_status) {
      e.sharing_status = d.sharing;
      changed = true;
    }
    return changed ? [e] : [];
  });

  const save = () => {
    setErrors([]);
    submit.mutate(entries, {
      onSuccess: (r) => {
        const errs = r.errors.map((x) => (typeof x === "string" ? x : JSON.stringify(x)));
        setErrors(errs);
        if (r.updated + r.created > 0) toast.success(`Saved ${r.updated + r.created} project${r.updated + r.created === 1 ? "" : "s"}`);
        if (errs.length) toast.warning(`${errs.length} entr${errs.length === 1 ? "y" : "ies"} could not be saved`);
        setDrafts({});
      },
      onError: (e) => toast.error("Could not save", { description: errorMessage(e) }),
    });
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle>4 · Name your projects</CardTitle>
        <CardDescription>
          The export only has project ids. Type each project's name as it appears in ChatGPT, or paste its URL from the address bar
          (chatgpt.com/g/g-p-…/project) to confirm which project it is. Set sharing so shared projects are never changed without approval.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {projects.isPending ? (
          <TableSkeleton rows={3} cols={3} />
        ) : projects.isError ? (
          <ErrorState error={projects.error} onRetry={() => void projects.refetch()} />
        ) : todo.length === 0 ? (
          <EmptyState icon={<CheckCircle2 />} title="Every project is named" description="Names and sharing status are known for all projects. You can still edit them on each project's page." />
        ) : (
          <ul className="space-y-3">
            {todo.map((p) => {
              const d = draftFor(p);
              const badUrl = urlProblems.includes(p);
              return (
                <li key={p.id} className="rounded-lg border p-4">
                  <div className="mb-3 flex flex-wrap items-center gap-2">
                    {p.name_known ? <Text value={p.current_name} className="font-medium" /> : <Badge variant="warning">Unnamed</Badge>}
                    <code className="truncate font-mono text-xs text-muted-foreground" title={p.id}>
                      {shortId(p.id, 18)}
                    </code>
                    <span className="text-xs text-muted-foreground">· {fmtCount(p.conversation_count)} conversations</span>
                    <SharingBadge status={p.sharing_status} />
                    {p.deep_link && (
                      <a href={p.deep_link} target="_blank" rel="noreferrer noopener" className="ml-auto inline-flex items-center gap-1 text-xs text-primary hover:underline">
                        Open in ChatGPT <ExternalLink className="size-3" />
                      </a>
                    )}
                  </div>
                  {(p.purpose || p.primary_topics.length > 0) && (
                    <p className="mb-3 text-sm text-muted-foreground">
                      Looks like: <Text value={p.purpose ?? p.primary_topics.join(", ")} />
                    </p>
                  )}
                  <div className="grid gap-3 md:grid-cols-[1fr_1fr_180px]">
                    <div className="space-y-1.5">
                      <Label htmlFor={`name-${p.id}`}>Name</Label>
                      <Input
                        id={`name-${p.id}`}
                        dir="auto"
                        placeholder={p.name_known ? p.current_name : "e.g. Finance"}
                        value={d.name}
                        onChange={(e) => update(p.id, { name: e.target.value }, p)}
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor={`url-${p.id}`} className="flex items-center gap-1">
                        <Link2 className="size-3.5" aria-hidden="true" /> or project URL
                      </Label>
                      <Input
                        id={`url-${p.id}`}
                        placeholder="https://chatgpt.com/g/g-p-…/project"
                        value={d.url}
                        aria-invalid={badUrl || undefined}
                        aria-describedby={badUrl ? `url-err-${p.id}` : undefined}
                        onChange={(e) => update(p.id, { url: e.target.value }, p)}
                      />
                      {badUrl && (
                        <p id={`url-err-${p.id}`} className="text-xs text-destructive">
                          This URL belongs to a different project (or is not a project URL).
                        </p>
                      )}
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor={`sharing-${p.id}`}>Sharing</Label>
                      <Select value={d.sharing} onValueChange={(v) => update(p.id, { sharing: v as SharingStatus }, p)}>
                        <SelectTrigger id={`sharing-${p.id}`}>
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="private">Private</SelectItem>
                          <SelectItem value="shared">Shared</SelectItem>
                          <SelectItem value="unknown">Unknown</SelectItem>
                        </SelectContent>
                      </Select>
                    </div>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
        {errors.length > 0 && (
          <Alert variant="warning">
            <X />
            <div>
              <AlertTitle>Some entries were not saved</AlertTitle>
              <AlertDescription>
                <ul className="list-disc pl-4">
                  {errors.map((e) => (
                    <li key={e}>{e}</li>
                  ))}
                </ul>
              </AlertDescription>
            </div>
          </Alert>
        )}
        {todo.length > 0 && (
          <div className="flex items-center justify-end gap-3">
            <span className="text-xs text-muted-foreground">{entries.length} change{entries.length === 1 ? "" : "s"}</span>
            <Button onClick={save} disabled={entries.length === 0 || urlProblems.length > 0 || submit.isPending}>
              {submit.isPending && <Loader2 className="animate-spin" />}
              Save project details
            </Button>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

function ImportHistory() {
  const imports = useImports();
  return (
    <Section title="Import history" description="Each import is an immutable snapshot; verification of applied plan items happens against the next one.">
      <Card>
        {imports.isPending ? (
          <TableSkeleton rows={3} cols={5} />
        ) : imports.isError ? (
          <ErrorState error={imports.error} onRetry={() => void imports.refetch()} className="m-4" />
        ) : imports.data.length === 0 ? (
          <p className="p-6 text-sm text-muted-foreground">No imports yet.</p>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>File</TableHead>
                <TableHead>Imported</TableHead>
                <TableHead>Status</TableHead>
                <TableHead className="text-right">New</TableHead>
                <TableHead className="text-right">Changed</TableHead>
                <TableHead className="text-right">Unchanged</TableHead>
                <TableHead>Missing fields</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {imports.data.map((r) => (
                <TableRow key={r.id}>
                  <TableCell className="max-w-[240px]">
                    <bdi className="block truncate font-mono text-xs">{r.source_name}</bdi>
                  </TableCell>
                  <TableCell className="whitespace-nowrap text-muted-foreground" title={fmtDateTime(r.imported_at)}>
                    {fmtRelative(r.imported_at)}
                  </TableCell>
                  <TableCell>
                    <Badge variant={r.status === "succeeded" ? "success" : r.status === "failed" ? "destructive" : "secondary"}>{r.status}</Badge>
                    {r.error && <p className="mt-1 text-xs text-destructive">{r.error}</p>}
                  </TableCell>
                  <TableCell className="tabular text-right">{fmtCount(r.stats?.conversations_new)}</TableCell>
                  <TableCell className="tabular text-right">{fmtCount(r.stats?.conversations_changed)}</TableCell>
                  <TableCell className="tabular text-right">{fmtCount(r.stats?.conversations_unchanged)}</TableCell>
                  <TableCell className="text-xs text-muted-foreground">
                    {r.missing_fields && Object.keys(r.missing_fields).length
                      ? Object.entries(r.missing_fields)
                          .map(([k, v]) => `${k} (${v})`)
                          .join(", ")
                      : "—"}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </Card>
    </Section>
  );
}

export default function ImportPage() {
  const [step, setStep] = useState<StepId>(1);
  const [jobId, setJobId] = useState<string | null>(null);
  const job = useJob(jobId);
  const projects = useProjects();
  const done = new Set<StepId>();
  if (jobId || step > 1) done.add(1);
  if (jobId) done.add(2);
  if (job.data?.status === "succeeded") done.add(3);
  if (projects.data && projects.data.length > 0 && projects.data.every((p) => p.name_known && p.sharing_status !== "unknown")) done.add(4);

  return (
    <div className="space-y-6">
      <PageHeader
        title="Import"
        description="Bring in your ChatGPT export, let the pipeline analyse it, then tell the organizer what your projects are called."
      />
      <Stepper step={step} onStep={setStep} done={done} />
      {step === 1 && <ExportInstructions onNext={() => setStep(2)} />}
      {step === 2 && (
        <UploadStep
          onUploaded={(id) => {
            setJobId(id);
            setStep(3);
          }}
        />
      )}
      {step === 3 && <JobStep jobId={jobId} onDone={() => setStep(4)} />}
      {step === 4 && <NameProjectsStep />}
      <LiveSyncSection />
      <ImportHistory />
    </div>
  );
}
