import { ArrowLeft, ArrowRight, GitCompareArrows, Pencil, PenLine } from "lucide-react";
import { type FormEvent, type ReactNode, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { toast } from "sonner";

import { errorMessage } from "@/api/errors";
import { usePatchProject, useProject } from "@/api/queries";
import type { ProjectDetail, SharingStatus } from "@/api/types";
import { SharingBadge, UnnamedBadge } from "@/components/badges";
import { Chips } from "@/components/Chips";
import { ConfidenceBar } from "@/components/ConfidenceBar";
import { ConversationList } from "@/components/ConversationList";
import { OpenInChatGPT } from "@/components/OpenInChatGPT";
import { EmptyState, ErrorState } from "@/components/states";
import { Text } from "@/components/Text";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input, Textarea } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { fmtCount, fmtPercent, humanize } from "@/lib/format";

function EditDialog({ detail, open, onOpenChange }: { detail: ProjectDetail; open: boolean; onOpenChange: (o: boolean) => void }) {
  const p = detail.project;
  const patch = usePatchProject(p.id);
  const [name, setName] = useState(p.name_known ? p.current_name : "");
  const [sharing, setSharing] = useState<SharingStatus>(p.sharing_status);
  const [instructions, setInstructions] = useState("");

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const body: { name?: string; sharing_status?: SharingStatus; instructions?: string } = {};
    if (name.trim() && name.trim() !== p.current_name) body.name = name.trim();
    if (sharing !== p.sharing_status) body.sharing_status = sharing;
    if (instructions.trim()) body.instructions = instructions.trim();
    if (!Object.keys(body).length) {
      onOpenChange(false);
      return;
    }
    patch.mutate(body, {
      onSuccess: () => {
        toast.success("Project updated", { description: body.name ? "The previous name is kept as an alias." : undefined });
        onOpenChange(false);
      },
      onError: (err) => toast.error("Could not update the project", { description: errorMessage(err) }),
    });
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <form onSubmit={submit} className="grid gap-4">
          <DialogHeader>
            <DialogTitle>Edit project details</DialogTitle>
            <DialogDescription>
              These are facts you provide (the export does not contain them). This changes the organizer's records only, never ChatGPT.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1.5">
            <Label htmlFor="edit-name">Name as it appears in ChatGPT</Label>
            <Input id="edit-name" dir="auto" value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. Finance" />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="edit-sharing">Sharing</Label>
            <Select value={sharing} onValueChange={(v) => setSharing(v as SharingStatus)}>
              <SelectTrigger id="edit-sharing">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="private">Private</SelectItem>
                <SelectItem value="shared">Shared</SelectItem>
                <SelectItem value="unknown">Unknown</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="edit-instructions">Project instructions (optional)</Label>
            <Textarea id="edit-instructions" dir="auto" value={instructions} onChange={(e) => setInstructions(e.target.value)} placeholder="Paste the project's custom instructions to improve its profile" />
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={patch.isPending}>
              Save
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="space-y-1.5">
      <p className="text-xs font-medium text-muted-foreground">{label}</p>
      <div className="text-sm">{children}</div>
    </div>
  );
}

export default function ProjectDetailPage() {
  const { id = "" } = useParams();
  const q = useProject(id);
  const [editing, setEditing] = useState(false);

  if (q.isPending) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-8 w-64" />
        <Skeleton className="h-48 rounded-xl" />
        <Skeleton className="h-48 rounded-xl" />
      </div>
    );
  }
  if (q.isError) return <ErrorState error={q.error} onRetry={() => void q.refetch()} />;

  const { project: p, profile, aliases, representative, outliers, name_proposal: np, overlaps } = q.data;

  return (
    <div className="space-y-6">
      <div>
        <Link to="/projects" className="mb-3 inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground">
          <ArrowLeft className="size-4" /> Projects
        </Link>
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0 space-y-2">
            <h1 className="text-xl font-semibold tracking-tight sm:text-2xl">
              <Text value={p.current_name} />
            </h1>
            <div className="flex flex-wrap items-center gap-1.5">
              {!p.name_known && <UnnamedBadge />}
              <SharingBadge status={p.sharing_status} />
              {p.is_empty && <Badge variant="muted">Empty</Badge>}
              {p.is_ambiguous && <Badge variant="warning">Ambiguous</Badge>}
              <Badge variant="outline">{fmtCount(p.conversation_count)} conversations</Badge>
              <code className="truncate font-mono text-xs text-muted-foreground">{p.id}</code>
            </div>
          </div>
          <div className="flex flex-wrap gap-2">
            <OpenInChatGPT href={p.deep_link} />
            <Button size="sm" onClick={() => setEditing(true)}>
              <Pencil /> Edit name & sharing
            </Button>
          </div>
        </div>
      </div>

      {!p.name_known && (
        <Card className="border-warning/40 bg-warning/5">
          <CardContent className="flex flex-col gap-2 p-4 text-sm sm:flex-row sm:items-center">
            <p className="flex-1">The export does not include this project's name. Name it so plans and reviews show the name you see in ChatGPT.</p>
            <Button size="sm" variant="outline" onClick={() => setEditing(true)}>
              Name this project
            </Button>
          </CardContent>
        </Card>
      )}

      <div className="grid gap-4 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader>
            <CardTitle>Profile</CardTitle>
            <CardDescription>
              {profile
                ? `Version ${profile.profile_version} · ${profile.method === "llm" ? "LLM" : "heuristic"} · built from ${fmtCount(profile.conversation_count)} conversations`
                : "No profile: the project is empty or has not been profiled yet."}
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-5">
            {profile ? (
              <>
                <Field label="Purpose">
                  <Text value={profile.purpose} as="p" fallback="Not enough evidence to state a purpose." />
                </Field>
                <div className="grid gap-5 sm:grid-cols-2">
                  <Field label="Primary topics">
                    <Chips items={profile.primary_topics} />
                  </Field>
                  <Field label="Excluded topics">
                    <Chips items={profile.excluded_topics} variant="negative" />
                  </Field>
                  <Field label="Unique entities">
                    <Chips items={profile.unique_entities} variant="muted" />
                  </Field>
                  <Field label="Aliases">
                    {aliases.length ? (
                      <ul className="flex flex-wrap gap-1.5">
                        {aliases.map((a) => (
                          <li key={a.alias} className="rounded-full border px-2 py-0.5 text-xs" title={`Source: ${humanize(a.source)}`}>
                            <Text value={a.alias} />
                          </li>
                        ))}
                      </ul>
                    ) : (
                      <span className="text-muted-foreground">—</span>
                    )}
                  </Field>
                </div>
                <Field label="Profile confidence">
                  <ConfidenceBar value={profile.profile_confidence} className="max-w-xs" />
                </Field>
              </>
            ) : (
              <EmptyState title="Nothing to profile" description="Empty or ambiguous projects are never renamed or described by guesswork." className="py-8" />
            )}
          </CardContent>
        </Card>

        <div className="space-y-4">
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <PenLine className="size-4" aria-hidden="true" /> Rename proposal
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3 text-sm">
              {np && np.proposed_name ? (
                <>
                  <div className="flex flex-wrap items-center gap-2">
                    <Text value={np.current_name} className="text-muted-foreground line-through" />
                    <ArrowRight className="size-4 text-muted-foreground" aria-hidden="true" />
                    <Text value={np.proposed_name} className="font-semibold" />
                  </div>
                  <ConfidenceBar value={np.calibrated_confidence ?? np.confidence} basis={np.calibrated_confidence !== null ? "calibrated" : "raw"} />
                  {np.rationale && <Text value={np.rationale} as="p" className="text-muted-foreground" />}
                  <div className="flex items-center justify-between gap-2">
                    <Badge variant={np.status === "approved" ? "success" : np.status === "rejected" ? "muted" : "warning"}>{humanize(np.status)}</Badge>
                    <Link to="/names" className="text-xs text-primary hover:underline">
                      Decide on the Renames page
                    </Link>
                  </div>
                </>
              ) : np ? (
                <p className="text-muted-foreground">Keep the current name. {np.rationale && <Text value={np.rationale} />}</p>
              ) : (
                <p className="text-muted-foreground">No proposal.</p>
              )}
            </CardContent>
          </Card>
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <GitCompareArrows className="size-4" aria-hidden="true" /> Overlaps
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3 text-sm">
              {overlaps.length ? (
                overlaps.map((o) => {
                  const otherId = o.project_a === p.id ? o.project_b : o.project_a;
                  const otherName = o.project_a === p.id ? o.project_b_name : o.project_a_name;
                  return (
                    <div key={`${o.project_a}-${o.project_b}`} className="space-y-1">
                      <div className="flex items-center justify-between gap-2">
                        <Link to={`/projects/${encodeURIComponent(otherId)}`} className="min-w-0 font-medium hover:underline">
                          <Text value={otherName} lines={1} />
                        </Link>
                        <Badge variant="outline">
                          {humanize(o.relation)} · {fmtPercent(o.similarity)}
                        </Badge>
                      </div>
                      <Text value={o.suggestion} as="p" className="text-xs text-muted-foreground" />
                    </div>
                  );
                })
              ) : (
                <p className="text-muted-foreground">No overlapping projects.</p>
              )}
            </CardContent>
          </Card>
        </div>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Representative conversations</CardTitle>
            <CardDescription>Closest to the project's centre; they define what belongs here.</CardDescription>
          </CardHeader>
          <CardContent>
            <ConversationList items={representative} empty="No representative conversations yet." />
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Outliers</CardTitle>
            <CardDescription>In this project but unlike the rest: candidates for a move.</CardDescription>
          </CardHeader>
          <CardContent>
            <ConversationList items={outliers} empty="No outliers." />
          </CardContent>
        </Card>
      </div>

      <div className="flex justify-end">
        <Button asChild variant="outline" size="sm">
          <Link to={`/conversations?project_id=${encodeURIComponent(p.id)}`}>
            All conversations in this project <ArrowRight />
          </Link>
        </Button>
      </div>

      {editing && <EditDialog detail={q.data} open={editing} onOpenChange={setEditing} />}
    </div>
  );
}
