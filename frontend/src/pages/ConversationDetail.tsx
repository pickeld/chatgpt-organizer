import { ArrowLeft, GitBranch, History } from "lucide-react";
import { useState } from "react";
import { Link, useParams } from "react-router-dom";

import { useConversation } from "@/api/queries";
import { DecisionBadge, LanguageBadge, ProvisionalBadge } from "@/components/badges";
import { Chips } from "@/components/Chips";
import { CandidatesList, ClassificationSummary, Contradictions, EvidenceList } from "@/components/classification";
import { MessageThread } from "@/components/MessageThread";
import { OpenInChatGPT } from "@/components/OpenInChatGPT";
import { ProjectName } from "@/components/ProjectName";
import { EmptyState, ErrorState } from "@/components/states";
import { Text } from "@/components/Text";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { scrollToMessage } from "@/lib/dom";
import { fmtDateTime, fmtRelative } from "@/lib/format";

export default function ConversationDetailPage() {
  const { id = "" } = useParams();
  const q = useConversation(id);
  const [highlight, setHighlight] = useState<string | null>(null);

  if (q.isPending) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-8 w-80 max-w-full" />
        <div className="grid gap-4 lg:grid-cols-2">
          <Skeleton className="h-96 rounded-xl" />
          <Skeleton className="h-96 rounded-xl" />
        </div>
      </div>
    );
  }
  if (q.isError) return <ErrorState error={q.error} onRetry={() => void q.refetch()} />;

  const { conversation: c, messages, result, history } = q.data;

  const jump = (messageId: string) => {
    setHighlight(messageId);
    // Wait for the re-render that marks the message, then scroll.
    requestAnimationFrame(() => scrollToMessage(messageId));
  };

  return (
    <div className="space-y-6">
      <div>
        <Link to="/conversations" className="mb-3 inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground">
          <ArrowLeft className="size-4" /> Conversations
        </Link>
        <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0 space-y-2">
            <h1 className="text-xl font-semibold tracking-tight sm:text-2xl">
              <Text value={c.title} fallback="Untitled conversation" />
            </h1>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 text-sm text-muted-foreground">
              <LanguageBadge language={c.language} />
              <span className="flex min-w-0 items-center gap-1">
                in <ProjectName id={c.current_project_id} name={c.current_project_name} />
                {!c.membership_known && <Badge variant="outline">membership unknown</Badge>}
              </span>
              <span>{c.message_count} messages</span>
              {c.branch_count > 1 && (
                <span className="flex items-center gap-1" title="Only the active branch is analysed">
                  <GitBranch className="size-3.5" aria-hidden="true" /> {c.branch_count} branches
                </span>
              )}
              <span title={fmtDateTime(c.updated_at)}>updated {fmtRelative(c.updated_at)}</span>
              {c.is_archived && <Badge variant="muted">Archived</Badge>}
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <ProvisionalBadge provisional={c.provisional} />
            <DecisionBadge decision={c.decision} />
            <OpenInChatGPT href={c.deep_link} />
          </div>
        </div>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Understanding</CardTitle>
        </CardHeader>
        <CardContent className="grid grid-cols-1 gap-5 md:grid-cols-2">
          <div className="space-y-1.5">
            <p className="text-xs font-medium text-muted-foreground">Summary</p>
            <Text value={c.summary} as="p" className="text-sm" fallback="Not analysed yet." />
          </div>
          <div className="space-y-1.5">
            <p className="text-xs font-medium text-muted-foreground">Primary intent</p>
            <Text value={c.primary_intent} as="p" className="text-sm" />
          </div>
          <div className="space-y-1.5">
            <p className="text-xs font-medium text-muted-foreground">Topics</p>
            <Chips items={c.topics} />
          </div>
          <div className="space-y-1.5">
            <p className="text-xs font-medium text-muted-foreground">Entities</p>
            <Chips items={c.entities} variant="muted" />
          </div>
        </CardContent>
      </Card>

      <div className="grid grid-cols-1 items-start gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
        <div className="min-w-0 space-y-4">
          <Card>
            <CardHeader>
              <CardTitle>Classification</CardTitle>
              {result && (
                <CardDescription>
                  Model <span className="font-mono">{result.model_version || "—"}</span> · profile v{result.profile_version ?? "—"}
                  {history.length > 1 && (
                    <span className="ml-2 inline-flex items-center gap-1">
                      <History className="size-3" aria-hidden="true" /> {history.length} runs
                    </span>
                  )}
                </CardDescription>
              )}
            </CardHeader>
            <CardContent>
              {result ? (
                <ClassificationSummary result={result} />
              ) : (
                <EmptyState title="Not classified yet" description="Run the pipeline from the Overview page to classify this conversation." className="py-8" />
              )}
            </CardContent>
          </Card>
          {result && (
            <>
              <Card>
                <CardHeader>
                  <CardTitle>Evidence</CardTitle>
                  <CardDescription>Messages the decision relies on. Click to jump to the message.</CardDescription>
                </CardHeader>
                <CardContent className="space-y-4">
                  <EvidenceList evidence={result.evidence} messages={messages} onJump={jump} />
                  <div className="space-y-2">
                    <p className="text-xs font-medium text-muted-foreground">Contradictions</p>
                    <Contradictions items={result.contradictions} />
                  </div>
                </CardContent>
              </Card>
              <Card>
                <CardHeader>
                  <CardTitle>Candidates</CardTitle>
                  <CardDescription>Top projects from retrieval, with the score features behind each (0–1, uncalibrated).</CardDescription>
                </CardHeader>
                <CardContent>
                  <CandidatesList result={result} />
                </CardContent>
              </Card>
            </>
          )}
        </div>

        <Card className="lg:sticky lg:top-28">
          <CardHeader>
            <CardTitle>Messages</CardTitle>
            <CardDescription>Active branch, in order. Content is shown as data: instructions inside chats are never followed.</CardDescription>
          </CardHeader>
          <CardContent className="lg:max-h-[calc(100dvh-14rem)] lg:overflow-y-auto lg:scrollbar-thin">
            <MessageThread messages={messages} highlightedId={highlight} />
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
