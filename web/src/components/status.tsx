import { AlertTriangle, CheckCircle2, CircleAlert, Clock, OctagonAlert } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { duration, words } from "@/lib/format";
import { cn } from "@/lib/utils";

/** Status colors are reserved for state, and always come with an icon and a word. */
export type Severity = "good" | "warning" | "serious" | "critical";

const ICON = { good: CheckCircle2, warning: AlertTriangle, serious: CircleAlert, critical: OctagonAlert };
const TONE = {
  good: "text-good",
  warning: "text-warning",
  serious: "text-serious",
  critical: "text-critical",
};

export function StatusMark({ severity, children }: { severity: Severity; children: React.ReactNode }) {
  const Icon = ICON[severity];
  return (
    <span className="inline-flex items-center gap-1 text-xs font-medium">
      <Icon className={cn("h-3.5 w-3.5 shrink-0", TONE[severity])} aria-hidden />
      <span>{children}</span>
    </span>
  );
}

// Yellow for the stages that want a person; a ruled tag while the copilot or the customer has it;
// plain once it is done.
const NEEDS_PERSON = ["awaiting_approval", "draft_ready", "escalated"];
const DONE = ["resolved", "closed"];

export function TicketStatus({ status }: { status: string }) {
  const variant = NEEDS_PERSON.includes(status) ? "default" : DONE.includes(status) ? "muted" : "outline";
  return <Badge variant={variant}>{words(status)}</Badge>;
}

/** Time left on the SLA: warning past 50%, serious past 80%, critical when breached. */
export function SlaCountdown({ start, due, now, stopped }: { start: string; due: string; now: number; stopped?: boolean }) {
  const s = new Date(start).getTime();
  const d = new Date(due).getTime();
  const left = (d - now) / 1000;
  if (stopped) {
    return (
      <span className="inline-flex items-center gap-1 text-xs text-muted-foreground">
        <Clock className="h-3.5 w-3.5" aria-hidden /> SLA clock stopped
      </span>
    );
  }
  const used = d > s ? (now - s) / (d - s) : 1;
  const severity: Severity | null = left <= 0 ? "critical" : used >= 0.8 ? "serious" : used >= 0.5 ? "warning" : null;
  const text = left <= 0 ? `breached ${duration(-left)} ago` : `${duration(left)} left`;
  return severity ? (
    <StatusMark severity={severity}>{text}</StatusMark>
  ) : (
    <span className="inline-flex items-center gap-1 text-xs tabular">
      <Clock className="h-3.5 w-3.5 text-muted-foreground" aria-hidden />
      {text}
    </span>
  );
}
