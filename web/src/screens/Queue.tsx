import { useMemo, useState } from "react";

import { LiveIndicator } from "@/components/LiveIndicator";
import { SlaCountdown, TicketStatus } from "@/components/status";
import { Badge } from "@/components/ui/badge";
import { PageHeader, Stat, type StatTone } from "@/components/layout";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { TBody, TD, TH, THead, TR, Table } from "@/components/ui/table";
import { api, type LiveQueue } from "@/lib/api";
import { syncClock, useNow } from "@/lib/clock";
import { duration, words } from "@/lib/format";
import { href } from "@/lib/route";
import { useLive } from "@/lib/live";
import { cn } from "@/lib/utils";

// The stages a ticket moves through, in order. The SLA clock is paused while the customer has
// to answer.
const STAGES = ["received", "processing", "awaiting_approval", "draft_ready", "escalated", "awaiting_customer"];

// Who the ticket is waiting on. Yellow is the one that wants a person now.
const GROUPS: { key: StatTone; label: string; stages: string[] }[] = [
  { key: "accent", label: "Waiting on a person", stages: ["awaiting_approval", "draft_ready", "escalated"] },
  { key: "light", label: "With the copilot", stages: ["received", "processing"] },
  { key: "dark", label: "Waiting on the customer", stages: ["awaiting_customer"] },
];
const toneOf = (stage: string): StatTone => GROUPS.find((g) => g.stages.includes(stage))?.key ?? "light";

const FILL: Record<StatTone, string> = { accent: "bg-accent", light: "bg-neutral-light", dark: "bg-neutral-dark" };

/** One bar split by who each open ticket is waiting on, each part named with its count. */
function StageBar({ groups, total }: { groups: { key: StatTone; label: string; n: number }[]; total: number }) {
  return (
    <div className="flex flex-col gap-2">
      <div className="flex h-6 gap-[2px] overflow-hidden rounded-sm bg-muted" role="img"
           aria-label={groups.map((g) => `${g.label}: ${g.n}`).join(", ")}>
        {total > 0 && groups.filter((g) => g.n > 0).map((g) => (
          <div key={g.key} className={FILL[g.key]} style={{ flexGrow: g.n, flexBasis: 0 }}
               title={`${g.label}: ${g.n} of ${total}`} />
        ))}
      </div>
      <ul className="flex flex-wrap gap-x-5 gap-y-1 text-xs text-muted-foreground">
        {groups.map((g) => (
          <li key={g.key} className="inline-flex items-center gap-1.5">
            <span className={cn("h-2.5 w-2.5 rounded-[2px]", FILL[g.key])} aria-hidden />
            {g.label} <span className="font-medium text-foreground tabular">{g.n}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function Queue() {
  const { data, error, live } = useLive(async () => {
    const q = await api<LiveQueue>("/v1/queue");
    syncClock(q.server_time);
    return q;
  }, (e) => e.kind === "ticket" || e.kind === "approval");
  const now = useNow();
  const [stage, setStage] = useState<string | null>(null);

  const tickets = useMemo(
    () => (data?.tickets ?? []).filter((t) => !stage || t.status === stage),
    [data, stage],
  );
  const breached = (data?.tickets ?? []).filter(
    (t) => t.status !== "awaiting_customer" && new Date(t.sla_due_at).getTime() <= now,
  ).length;

  const counts = data?.counts ?? {};
  const groups = GROUPS.map((g) => ({ ...g, n: g.stages.reduce((sum, s) => sum + (counts[s] ?? 0), 0) }));
  const open = groups.reduce((sum, g) => sum + g.n, 0);

  return (
    <div className="flex flex-col gap-6">
      <PageHeader title="Live queue"
                  description="Open tickets by stage, the most urgent SLA first. Updates as tickets move."
                  actions={<LiveIndicator live={live} />} />

      <Card>
        <CardHeader className="flex-row items-center justify-between">
          <CardTitle>Open tickets by stage</CardTitle>
          <span className="label-caps text-muted-foreground">{stage ? "Click again to show all" : "Click a stage to filter"}</span>
        </CardHeader>
        <CardContent className="flex flex-col gap-5">
          <div className="grid grid-cols-2 gap-x-4 gap-y-3 sm:grid-cols-3 lg:grid-cols-6" role="group" aria-label="Filter by stage">
            {STAGES.map((s) => (
              <button key={s} onClick={() => setStage(stage === s ? null : s)} aria-pressed={stage === s}
                      className={cn("cursor-pointer rounded-sm py-1 text-left transition-colors",
                                    "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-foreground",
                                    stage === s ? "bg-muted" : "hover:bg-muted/60")}>
                <Stat value={data ? counts[s] ?? 0 : "–"} label={words(s)} tone={toneOf(s)} />
              </button>
            ))}
          </div>
          <StageBar groups={groups} total={open} />
        </CardContent>
      </Card>

      {error && <p role="alert" className="text-sm text-critical">{error}</p>}
      <Card>
        <CardContent className="px-2 pt-1 pb-2">
          <div className="mx-5 flex items-center justify-between border-b-2 border-rule pt-5 pb-3">
            <h2 className="text-base font-semibold tracking-tight">{tickets.length} {stage ? words(stage).toLowerCase() : "open"} tickets</h2>
            {breached > 0 && <Badge>{breached} past their SLA</Badge>}
          </div>
          <Table>
            <THead>
              <TR>
                <TH>Ticket</TH><TH>Stage</TH><TH>SLA</TH><TH>Priority</TH><TH>Tier</TH>
                <TH>Category</TH><TH>Queue</TH><TH>Age</TH>
              </TR>
            </THead>
            <TBody>
              {tickets.map((t) => (
                <TR key={t.id} className="hover:bg-muted/60">
                  <TD>
                    <a href={href.ticket(t.ref)} className="font-semibold underline-offset-2 hover:underline">{t.ref}</a>
                    <div className="max-w-xs truncate text-xs text-muted-foreground">{t.subject ?? "(no subject)"}</div>
                  </TD>
                  <TD>
                    <TicketStatus status={t.status} />
                    {t.pending_approvals > 0 && (
                      <div className="mt-1 text-xs text-muted-foreground">{t.pending_approvals} approval pending</div>
                    )}
                  </TD>
                  <TD><SlaCountdown start={t.sla_started_at} due={t.sla_due_at} now={now}
                                    stopped={t.status === "awaiting_customer"} /></TD>
                  <TD><Badge variant={t.priority === "urgent" ? "default" : t.priority === "high" ? "outline" : "muted"}>{t.priority}</Badge></TD>
                  <TD className="text-xs">{t.tier}</TD>
                  <TD className="text-xs">{words(t.category) || "–"}</TD>
                  <TD className="text-xs">{t.queue ?? "–"}</TD>
                  <TD className="text-xs tabular">{duration((now - new Date(t.created_at).getTime()) / 1000)}</TD>
                </TR>
              ))}
              {data && tickets.length === 0 && (
                <TR><TD colSpan={8} className="py-8 text-center text-sm text-muted-foreground">Nothing here.</TD></TR>
              )}
            </TBody>
          </Table>
        </CardContent>
      </Card>
    </div>
  );
}
