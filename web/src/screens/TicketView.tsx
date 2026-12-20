import { ExternalLink, ShieldCheck, ShieldAlert } from "lucide-react";
import { useRef } from "react";

import { PageHeader } from "@/components/layout";
import { LiveIndicator } from "@/components/LiveIndicator";
import { SlaCountdown, StatusMark, TicketStatus } from "@/components/status";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { TBody, TD, TH, THead, TR, Table } from "@/components/ui/table";
import { api, type AuditTrail, type TicketDetail } from "@/lib/api";
import { useNow } from "@/lib/clock";
import { int, usd, when, words } from "@/lib/format";
import { useLive } from "@/lib/live";
import { href } from "@/lib/route";

type Loaded = { t: TicketDetail; audit: AuditTrail };

export function TicketView({ ticketKey }: { ticketKey: string }) {
  const ticketId = useRef<number | null>(null);
  const { data, error, live } = useLive<Loaded>(
    async () => {
      const [t, audit] = await Promise.all([
        api<TicketDetail>(`/v1/tickets/${encodeURIComponent(ticketKey)}`),
        api<AuditTrail>(`/v1/tickets/${encodeURIComponent(ticketKey)}/audit`),
      ]);
      ticketId.current = t.id;
      return { t, audit };
    },
    (e) => e.ticket_id != null && e.ticket_id === ticketId.current,
    [ticketKey],
  );
  const now = useNow(5000);

  if (error) return <p role="alert" className="text-sm text-critical">{error}</p>;
  if (!data) return <p className="text-sm text-muted-foreground">Loading…</p>;
  const { t, audit } = data;

  return (
    <div className="flex flex-col gap-6">
      <a href={href.queue} className="label-caps text-muted-foreground hover:text-foreground">← Live queue</a>
      <PageHeader
        title={<>{t.ref} <TicketStatus status={t.status} /></>}
        description={<>
          <p className="text-base text-foreground">{t.subject ?? "(no subject)"}</p>
          <p className="mt-1 text-xs">
            {t.contact_name ?? t.contact_email} · {t.customer_id ?? "unknown customer"} · {t.tier} · priority {t.priority}
            {" · "}{t.channel}{t.language ? ` · ${t.language}` : ""}{t.queue ? ` · queue ${t.queue}` : ""}
          </p>
        </>}
        actions={<div className="flex flex-col items-end gap-1">
          <SlaCountdown start={t.created_at} due={t.sla_due_at} now={now}
                        stopped={["awaiting_customer", "resolved", "closed"].includes(t.status)} />
          <LiveIndicator live={live} />
        </div>} />
      {t.escalation_reason && (
        <Card className="border-l-[3px] border-serious"><CardContent className="pt-4 text-sm">
          <StatusMark severity="serious">Escalated</StatusMark>
          <p className="mt-1">{t.escalation_reason}</p>
        </CardContent></Card>
      )}

      <div className="grid gap-4 lg:grid-cols-3">
        <div className="flex flex-col gap-4 lg:col-span-2">
          <Card>
            <CardHeader><CardTitle>Conversation</CardTitle></CardHeader>
            <CardContent className="flex flex-col gap-2">
              {t.messages.map((m) => (
                <div key={m.id} className={m.direction === "inbound" ? "rounded-sm border-l-[3px] border-neutral-dark bg-muted p-3"
                  : m.direction === "internal" ? "rounded-sm border border-dashed border-border p-3"
                  : "rounded-sm border-l-[3px] border-accent bg-muted/50 p-3"}>
                  <div className="mb-1 flex justify-between text-xs text-muted-foreground">
                    <span><span className="label-caps text-foreground">{m.direction}</span> · {m.author}{m.delivery_status ? ` · ${m.delivery_status}` : ""}</span>
                    <span>{when(m.created_at)}</span>
                  </div>
                  <p className="whitespace-pre-wrap text-sm">{m.body}</p>
                </div>
              ))}
            </CardContent>
          </Card>

          {t.issues.length > 0 && (
            <Card>
              <CardHeader>
                <CardTitle>Issues and evidence</CardTitle>
                <CardDescription>What triage found, and the knowledge-base passages each draft relied on.</CardDescription>
              </CardHeader>
              <CardContent className="flex flex-col gap-3">
                {t.issues.map((i) => (
                  <div key={i.id} className="rounded-sm border border-border p-3">
                    <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
                      {words(i.category)} <Badge variant="muted">{i.status}</Badge>
                      <span className="text-xs font-normal text-muted-foreground">run {i.run_id} · {i.product_area} · {i.urgency}</span>
                    </div>
                    {i.summary && <p className="mt-1 text-xs">{i.summary}</p>}
                    {i.evidence.length > 0 && (
                      <Table className="mt-2">
                        <THead><TR><TH>#</TH><TH>Passage</TH><TH className="text-right">Score</TH></TR></THead>
                        <TBody>
                          {i.evidence.map((e) => (
                            <TR key={e.chunk_id}>
                              <TD className="text-xs">{e.rank}</TD>
                              <TD className="text-xs">
                                {e.title ?? e.chunk_id}{e.is_policy && <Badge variant="outline" className="ml-2">policy</Badge>}
                                <div className="text-muted-foreground">{e.chunk_id}</div>
                              </TD>
                              <TD className="text-right text-xs">{e.rerank_score?.toFixed(3) ?? "–"}</TD>
                            </TR>
                          ))}
                        </TBody>
                      </Table>
                    )}
                  </div>
                ))}
              </CardContent>
            </Card>
          )}

          {(t.proposals.length > 0 || t.approvals.length > 0) && (
            <Card>
              <CardHeader>
                <CardTitle>Proposals and decisions</CardTitle>
                <CardDescription>Every action the model proposed, what policy said, and what happened.</CardDescription>
              </CardHeader>
              <CardContent>
                <Table>
                  <THead><TR><TH>Action</TH><TH>Params</TH><TH>Policy</TH><TH>Approval</TH><TH>Executed</TH></TR></THead>
                  <TBody>
                    {t.proposals.map((p) => {
                      const approval = t.approvals.find((a) => a.action_type === p.action_type);
                      return (
                        <TR key={p.id}>
                          <TD className="text-xs font-medium">{words(p.action_type)}</TD>
                          <TD><code className="text-xs">{JSON.stringify(p.params)}</code></TD>
                          <TD className="text-xs">
                            {words(p.policy_outcome)}{p.required_role ? ` (${words(p.required_role)})` : ""}
                            {p.policy_reasons?.length ? <div className="text-muted-foreground">{p.policy_reasons.join("; ")}</div> : null}
                          </TD>
                          <TD className="text-xs">
                            {approval ? `${approval.status}${approval.decided_by ? ` by ${approval.decided_by}` : ""}` : "–"}
                            {approval?.comment && <div className="text-muted-foreground">“{approval.comment}”</div>}
                          </TD>
                          <TD className="text-xs">
                            {p.action_status === "succeeded" ? <StatusMark severity="good">succeeded</StatusMark>
                              : p.action_status === "failed" ? <StatusMark severity="critical">failed</StatusMark>
                              : p.action_status ?? "not run"}
                            {p.action_error && <div className="text-muted-foreground">{p.action_error}</div>}
                          </TD>
                        </TR>
                      );
                    })}
                  </TBody>
                </Table>
              </CardContent>
            </Card>
          )}

          {t.drafts.length > 0 && (
            <Card>
              <CardHeader><CardTitle>Drafts</CardTitle></CardHeader>
              <CardContent className="flex flex-col gap-3">
                {t.drafts.map((d) => (
                  <div key={d.id} className="rounded-sm border border-border p-3">
                    <div className="mb-1 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                      <Badge variant="muted">{d.status}</Badge>
                      {d.grounding.passed ? <StatusMark severity="good">grounded</StatusMark>
                                          : <StatusMark severity="serious">not grounded</StatusMark>}
                      <span>{d.model} · {d.prompt_version} · {when(d.created_at)}</span>
                    </div>
                    <p className="whitespace-pre-wrap text-sm">{d.reply}</p>
                    <p className="mt-1 text-xs text-muted-foreground">Cites: {d.citations.join(", ")}</p>
                  </div>
                ))}
              </CardContent>
            </Card>
          )}

          {t.briefs.length > 0 && (
            <Card>
              <CardHeader><CardTitle>Case brief for {t.briefs[0].queue}</CardTitle>
                <CardDescription>{t.briefs[0].model ? `Written by ${t.briefs[0].model}` : "Written by code"}</CardDescription>
              </CardHeader>
              <CardContent>
                <dl className="grid gap-2 text-xs">
                  {Object.entries(t.briefs[0].brief).map(([k, v]) => (
                    <div key={k}>
                      <dt className="label-caps text-muted-foreground">{words(k)}</dt>
                      <dd>{Array.isArray(v) ? <ul className="list-disc pl-5">{v.map((x, i) => <li key={i}>{String(x)}</li>)}</ul> : String(v)}</dd>
                    </div>
                  ))}
                </dl>
              </CardContent>
            </Card>
          )}
        </div>

        <div className="flex flex-col gap-4">
          <Card>
            <CardHeader>
              <CardTitle>Runs</CardTitle>
              <CardDescription>Each run of the case graph, and its trace in Langfuse.</CardDescription>
            </CardHeader>
            <CardContent className="flex flex-col gap-2">
              {t.runs.length === 0 && <p className="text-xs text-muted-foreground">Not run yet.</p>}
              {t.runs.map((r) => (
                <div key={r.id} className="rounded-sm border border-border p-2.5 text-xs">
                  <div className="flex items-center justify-between">
                    <span className="font-medium">Run {r.run_no} · {r.status}{r.outcome ? ` → ${words(r.outcome)}` : ""}</span>
                    {r.trace_url ? (
                      <a href={r.trace_url} target="_blank" rel="noreferrer"
                         className="inline-flex items-center gap-1 font-medium underline underline-offset-2">
                        Trace <ExternalLink className="h-3 w-3" aria-hidden />
                      </a>
                    ) : <span className="text-muted-foreground">no trace</span>}
                  </div>
                  <div className="text-muted-foreground">{when(r.started_at)} · graph {r.graph_version}</div>
                  {r.error && <div className="mt-1 text-critical">{r.error}</div>}
                </div>
              ))}
            </CardContent>
          </Card>

          {t.cost && (
            <Card>
              <CardHeader>
                <CardTitle>Model cost</CardTitle>
                <CardDescription>Notional, at the reference prices in models.yaml.</CardDescription>
              </CardHeader>
              <CardContent>
                <dl className="grid grid-cols-2 gap-y-1 text-xs tabular">
                  <dt className="text-muted-foreground">Model calls</dt><dd className="text-right">{int(t.cost.model_calls)}</dd>
                  <dt className="text-muted-foreground">Tokens in / out</dt>
                  <dd className="text-right">{int(t.cost.input_tokens)} / {int(t.cost.output_tokens)}</dd>
                  <dt className="text-muted-foreground">GPU time</dt><dd className="text-right">{Number(t.cost.compute_seconds).toFixed(1)} s</dd>
                  <dt className="text-muted-foreground">GPU cost</dt><dd className="text-right">{usd(Number(t.cost.gpu_cost_usd))}</dd>
                  <dt className="text-muted-foreground">Hosted-API equivalent</dt><dd className="text-right">{usd(Number(t.cost.api_cost_usd))}</dd>
                </dl>
              </CardContent>
            </Card>
          )}

          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                Audit timeline
                {audit.chain_intact
                  ? <span className="inline-flex items-center gap-1 text-xs font-normal"><ShieldCheck className="h-3.5 w-3.5 text-good" aria-hidden />chain intact</span>
                  : <span className="inline-flex items-center gap-1 text-xs font-normal"><ShieldAlert className="h-3.5 w-3.5 text-critical" aria-hidden />chain broken</span>}
              </CardTitle>
              <CardDescription>Append-only and hash-chained: every step, by whom.</CardDescription>
            </CardHeader>
            <CardContent>
              <ol className="relative ml-1 flex flex-col gap-3 border-l border-border pl-4">
                {audit.events.map((e) => (
                  <li key={e.seq} className="text-xs">
                    <span className="absolute -left-[5px] mt-1 h-2.5 w-2.5 rounded-full border-2 border-rule bg-accent" aria-hidden />
                    <div className="flex justify-between gap-2">
                      <span className="font-medium">{words(e.event_type)}</span>
                      <span className="text-muted-foreground tabular">#{e.seq}</span>
                    </div>
                    <div className="text-muted-foreground">{e.actor_type} · {e.actor_id} · {when(e.created_at)}</div>
                    <Summary payload={e.payload} />
                  </li>
                ))}
              </ol>
            </CardContent>
          </Card>
        </div>
      </div>
    </div>
  );
}

const SHOWN = ["queue", "code", "reason", "category", "outcome", "action_type", "passed", "attempt", "comment",
               "resolution_kind", "stage", "kind", "top_score"];

function Summary({ payload }: { payload: Record<string, unknown> }) {
  const bits = SHOWN.filter((k) => payload[k] != null && payload[k] !== "")
    .map((k) => `${words(k)}: ${typeof payload[k] === "object" ? JSON.stringify(payload[k]) : String(payload[k])}`);
  if (!bits.length) return null;
  return <div className="mt-0.5 break-words">{bits.join(" · ")}</div>;
}
