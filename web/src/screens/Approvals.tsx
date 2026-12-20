import { useState } from "react";

import { LiveIndicator } from "@/components/LiveIndicator";
import { SlaCountdown } from "@/components/status";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Textarea } from "@/components/ui/input";
import { Segmented } from "@/components/ui/segmented";
import { ApiError, api, type ApprovalCard, type Staff } from "@/lib/api";
import { useNow } from "@/lib/clock";
import { duration, when, words } from "@/lib/format";
import { useLive } from "@/lib/live";
import { href } from "@/lib/route";

type Status = "pending" | "approved" | "rejected" | "edited" | "expired";

export function Approvals({ staff }: { staff: Staff }) {
  const [status, setStatus] = useState<Status>("pending");
  const { data, error, live, reload } = useLive(
    () => api<ApprovalCard[]>(`/v1/approvals?status=${status}&limit=100`),
    (e) => e.kind === "approval",
    [status],
  );

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-lg font-semibold">Approval inbox</h1>
          <p className="text-sm text-muted-foreground">
            Approvals for your roles ({staff.roles.map(words).join(", ")}), oldest first.
          </p>
        </div>
        <div className="flex items-center gap-4">
          <Segmented label="Status" value={status} onChange={setStatus} options={[
            { value: "pending", label: "Pending" }, { value: "approved", label: "Approved" },
            { value: "edited", label: "Edited" }, { value: "rejected", label: "Rejected" },
            { value: "expired", label: "Expired" },
          ]} />
          <LiveIndicator live={live} />
        </div>
      </div>
      {error && <p role="alert" className="text-sm text-critical">{error}</p>}
      {data?.length === 0 && (
        <Card><CardContent className="py-10 text-center text-sm text-muted-foreground">
          No {status} approvals for your roles.
        </CardContent></Card>
      )}
      {data?.map((a) => <ApprovalItem key={a.id} a={a} onDecided={reload} />)}
    </div>
  );
}

function ApprovalItem({ a, onDecided }: { a: ApprovalCard; onDecided: () => void }) {
  const now = useNow(5000);
  const [comment, setComment] = useState("");
  const [params, setParams] = useState(JSON.stringify(a.params, null, 2));
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const waited = (now - new Date(a.created_at).getTime()) / 1000;

  async function decide(decision: "approve" | "reject" | "edit") {
    setBusy(true);
    setError(null);
    try {
      const body: Record<string, unknown> = { decision, comment: comment.trim() || null };
      if (decision === "edit") body.params = JSON.parse(params);
      await api(`/v1/approvals/${a.id}/decision`, { method: "POST", body: JSON.stringify(body) });
      onDecided();
    } catch (e) {
      setError(e instanceof SyntaxError ? "The edited params are not valid JSON" :
               e instanceof ApiError ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card>
      <CardHeader className="flex-row flex-wrap items-start justify-between gap-2">
        <div className="flex flex-col gap-1">
          <CardTitle className="flex items-center gap-2">
            {words(a.action_type)}
            <Badge variant="muted">{words(a.required_role)}</Badge>
          </CardTitle>
          <p className="text-xs text-muted-foreground">
            <a href={href.ticket(a.ticket_ref)} className="font-medium text-primary hover:underline">{a.ticket_ref}</a>
            {" · "}{a.subject ?? "(no subject)"} · {a.tier} · priority {a.priority} · requested by {a.requested_by}
          </p>
        </div>
        <div className="flex flex-col items-end gap-1 text-xs">
          {a.status === "pending" ? (
            <>
              <span className="text-muted-foreground">waiting {duration(waited)}</span>
              <SlaCountdown start={a.created_at} due={a.expires_at} now={now} />
            </>
          ) : (
            <span className="text-muted-foreground">{a.status} by {a.decided_by} · {when(a.decided_at)}</span>
          )}
        </div>
      </CardHeader>
      <CardContent className="grid gap-4 lg:grid-cols-2">
        <div className="flex flex-col gap-3 text-sm">
          <Section title="Proposed action">
            <pre className="overflow-x-auto rounded-md bg-muted p-2 text-xs">{JSON.stringify(a.params, null, 2)}</pre>
            {a.rationale && <p className="mt-2 text-xs text-muted-foreground">{a.rationale}</p>}
          </Section>
          <Section title={`Policy: ${words(a.policy_outcome)}`}>
            <ul className="list-disc pl-5 text-xs">
              {(a.policy_reasons ?? []).map((r, i) => <li key={i}>{r}</li>)}
            </ul>
          </Section>
          {a.comment && <Section title="Comment"><p className="text-xs">{a.comment}</p></Section>}
        </div>
        <div className="flex flex-col gap-3 text-sm">
          {a.draft && (
            <Section title="Drafted reply">
              <p className="whitespace-pre-wrap rounded-md bg-muted p-2 text-xs">{a.draft}</p>
            </Section>
          )}
          {a.evidence.length > 0 && (
            <Section title={`Evidence (${a.evidence.length})`}>
              {a.evidence.map((e) => (
                <details key={e.id} className="text-xs">
                  <summary className="cursor-pointer">{e.title} <span className="text-muted-foreground">[{e.id}]</span></summary>
                  <p className="mt-1 whitespace-pre-wrap text-muted-foreground">{e.content}</p>
                </details>
              ))}
            </Section>
          )}
        </div>
        {a.status === "pending" && (
          <div className="flex flex-col gap-2 lg:col-span-2">
            {a.can_decide ? (
              <>
                <Textarea placeholder="Comment (required to reject)" value={comment}
                          onChange={(e) => setComment(e.target.value)} aria-label="Comment" />
                {editing && (
                  <Textarea className="font-mono text-xs" rows={6} value={params}
                            onChange={(e) => setParams(e.target.value)} aria-label="Edited params" />
                )}
                {error && <p role="alert" className="text-xs text-critical">{error}</p>}
                <div className="flex flex-wrap gap-2">
                  <Button disabled={busy} onClick={() => decide("approve")}>Approve</Button>
                  <Button disabled={busy} variant="outline" onClick={() => (editing ? decide("edit") : setEditing(true))}>
                    {editing ? "Approve with edits" : "Edit…"}
                  </Button>
                  <Button disabled={busy || !comment.trim()} variant="destructive" onClick={() => decide("reject")}>Reject</Button>
                </div>
              </>
            ) : (
              <p className="text-xs text-muted-foreground">You requested this action, so someone else must decide it.</p>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section>
      <h4 className="mb-1 text-xs font-semibold uppercase tracking-wide text-muted-foreground">{title}</h4>
      {children}
    </section>
  );
}
