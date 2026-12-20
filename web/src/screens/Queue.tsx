import { useMemo, useState } from "react";

import { LiveIndicator } from "@/components/LiveIndicator";
import { SlaCountdown, TicketStatus } from "@/components/status";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent } from "@/components/ui/card";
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

  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-end justify-between gap-4">
        <div>
          <h1 className="text-lg font-semibold">Live queue</h1>
          <p className="text-sm text-muted-foreground">
            Open tickets by stage, the most urgent SLA first. Updates as tickets move.
          </p>
        </div>
        <LiveIndicator live={live} />
      </div>

      <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6" role="group" aria-label="Filter by stage">
        {STAGES.map((s) => (
          <button key={s} onClick={() => setStage(stage === s ? null : s)} aria-pressed={stage === s}
                  className={cn("rounded-lg border bg-card p-3 text-left transition-colors cursor-pointer",
                                stage === s ? "border-primary ring-2 ring-primary/20" : "border-border hover:bg-muted")}>
            <div className="text-xs text-muted-foreground">{words(s)}</div>
            <div className="text-2xl font-semibold tabular">{data?.counts[s] ?? "–"}</div>
          </button>
        ))}
      </div>

      {error && <p role="alert" className="text-sm text-critical">{error}</p>}
      <Card>
        <CardContent className="p-0">
          <div className="flex items-center justify-between px-4 py-3 text-xs text-muted-foreground">
            <span>{tickets.length} {stage ? words(stage) : "open"} tickets</span>
            {breached > 0 && <span className="font-medium text-foreground">{breached} past their SLA</span>}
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
                    <a href={href.ticket(t.ref)} className="font-medium text-primary hover:underline">{t.ref}</a>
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
                  <TD><Badge variant={t.priority === "urgent" || t.priority === "high" ? "outline" : "muted"}>{t.priority}</Badge></TD>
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
