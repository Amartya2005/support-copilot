import { Activity, BarChart3, Inbox, ListTodo, LogOut } from "lucide-react";
import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { session, whenSignedOut, type Staff } from "@/lib/api";
import { href, useRoute } from "@/lib/route";
import { cn } from "@/lib/utils";
import { Analytics } from "@/screens/Analytics";
import { Approvals } from "@/screens/Approvals";
import { Login } from "@/screens/Login";
import { Queue } from "@/screens/Queue";
import { TicketView } from "@/screens/TicketView";

const METRICS_ROLES = ["manager", "support_lead"];

export default function App() {
  const [staff, setStaff] = useState<Staff | null>(session.staff);
  const route = useRoute();

  useEffect(() => whenSignedOut(() => setStaff(null)), []);

  if (!staff || !session.token()) return <Login onSignedIn={setStaff} />;
  const canSeeMetrics = staff.roles.some((r) => METRICS_ROLES.includes(r));

  const nav = [
    { to: href.queue, label: "Live queue", icon: ListTodo, active: route.screen === "queue" || route.screen === "ticket" },
    { to: href.approvals, label: "Approvals", icon: Inbox, active: route.screen === "approvals" },
    ...(canSeeMetrics ? [{ to: href.analytics, label: "Analytics", icon: BarChart3, active: route.screen === "analytics" }] : []),
  ];

  return (
    <div className="min-h-screen">
      <header className="sticky top-0 z-10 border-b border-border bg-card/90 backdrop-blur">
        <div className="mx-auto flex h-14 max-w-7xl items-center gap-6 px-4">
          <a href={href.queue} className="flex items-center gap-2 text-sm font-semibold">
            <Activity className="h-4 w-4 text-primary" aria-hidden /> Support Copilot
          </a>
          <nav className="flex gap-1" aria-label="Screens">
            {nav.map((n) => (
              <a key={n.to} href={n.to} aria-current={n.active ? "page" : undefined}
                 className={cn("inline-flex h-8 items-center gap-1.5 rounded-md px-3 text-sm",
                               n.active ? "bg-muted font-medium" : "text-muted-foreground hover:text-foreground")}>
                <n.icon className="h-4 w-4" aria-hidden /> {n.label}
              </a>
            ))}
          </nav>
          <div className="ml-auto flex items-center gap-3 text-xs text-muted-foreground">
            <span className="hidden sm:inline">{staff.name} · {staff.roles.join(", ")}</span>
            <Button variant="ghost" size="sm" onClick={() => { session.clear(); setStaff(null); }}>
              <LogOut className="h-4 w-4" aria-hidden /> Sign out
            </Button>
          </div>
        </div>
      </header>
      <main className="mx-auto max-w-7xl px-4 py-6">
        {route.screen === "queue" && <Queue />}
        {route.screen === "approvals" && <Approvals staff={staff} />}
        {route.screen === "ticket" && <TicketView ticketKey={route.key} />}
        {route.screen === "analytics" &&
          (canSeeMetrics ? <Analytics /> : <p className="text-sm">The analytics are for managers and support leads.</p>)}
      </main>
    </div>
  );
}
