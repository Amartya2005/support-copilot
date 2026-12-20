import { BarChart3, Inbox, ListTodo, LogOut, UserRound, Zap } from "lucide-react";
import { useEffect, useState } from "react";

import { BrandMark } from "@/components/layout";
import { Segmented } from "@/components/ui/segmented";
import { session, whenSignedOut, type Staff } from "@/lib/api";
import { words } from "@/lib/format";
import { href, useRoute } from "@/lib/route";
import { cn } from "@/lib/utils";
import { Analytics } from "@/screens/Analytics";
import { Approvals } from "@/screens/Approvals";
import { Login } from "@/screens/Login";
import { Queue } from "@/screens/Queue";
import { TicketView } from "@/screens/TicketView";

const METRICS_ROLES = ["manager", "support_lead"];

type Area = "work" | "insights";

export default function App() {
  const [staff, setStaff] = useState<Staff | null>(session.staff);
  const route = useRoute();

  useEffect(() => whenSignedOut(() => setStaff(null)), []);

  if (!staff || !session.token()) return <Login onSignedIn={setStaff} />;
  const canSeeMetrics = staff.roles.some((r) => METRICS_ROLES.includes(r));
  const signOut = () => { session.clear(); setStaff(null); };

  const nav = [
    { to: href.queue, label: "Live queue", icon: ListTodo, area: "work" as Area,
      active: route.screen === "queue" || route.screen === "ticket" },
    { to: href.approvals, label: "Approvals", icon: Inbox, area: "work" as Area, active: route.screen === "approvals" },
    ...(canSeeMetrics
      ? [{ to: href.analytics, label: "Analytics", icon: BarChart3, area: "insights" as Area,
           active: route.screen === "analytics" }]
      : []),
  ];
  const area: Area = route.screen === "analytics" ? "insights" : "work";

  return (
    <div className="flex min-h-screen">
      {/* Icon rail: the mark, the workspace, and sign-out at the foot. */}
      <aside className="sticky top-0 flex h-screen w-14 shrink-0 flex-col items-center gap-3 bg-rail py-4">
        <a href={href.queue} aria-label="FocusTrigger Automation, home" className="p-1">
          <Zap className="h-5 w-5" strokeWidth={2.25} aria-hidden />
        </a>
        <div className="h-px w-7 bg-foreground/20" aria-hidden />
        <BrandMark className="h-8 w-8" />
        {/* On narrow screens the side panel is hidden, so the rail carries the screens. */}
        <nav className="mt-2 flex flex-col gap-1 md:hidden" aria-label="Screens">
          {nav.map((n) => (
            <a key={n.to} href={n.to} aria-label={n.label} aria-current={n.active ? "page" : undefined}
               className={cn("grid h-9 w-9 place-items-center rounded-sm",
                             n.active ? "bg-card" : "text-muted-foreground hover:text-foreground")}>
              <n.icon className="h-4 w-4" aria-hidden />
            </a>
          ))}
        </nav>
        <button onClick={signOut} aria-label="Sign out" title="Sign out"
                className="mt-auto grid h-9 w-9 cursor-pointer place-items-center rounded-sm text-foreground hover:bg-card
                           focus-visible:outline-2 focus-visible:outline-foreground">
          <LogOut className="h-4 w-4" aria-hidden />
        </button>
      </aside>

      {/* Side panel: the brand, the area toggle, the screens and who is signed in. */}
      <aside className="sticky top-0 hidden h-screen w-60 shrink-0 flex-col bg-sidebar px-4 py-5 md:flex">
        <div className="px-1">
          <div className="text-lg font-bold leading-tight tracking-tight">FocusTrigger Automation</div>
          <div className="label-caps mt-1 text-muted-foreground">Support Copilot</div>
        </div>
        {canSeeMetrics && (
          <Segmented className="mt-5 w-full" label="Area" value={area}
                     onChange={(v) => { window.location.hash = v === "insights" ? href.analytics : href.queue; }}
                     options={[{ value: "work", label: "Work" }, { value: "insights", label: "Insights" }]} />
        )}
        <nav className="mt-5 flex flex-col gap-0.5" aria-label="Screens">
          {nav.map((n) => (
            <a key={n.to} href={n.to} aria-current={n.active ? "page" : undefined}
               className={cn("flex h-9 items-center gap-2.5 rounded-sm px-2.5 text-sm",
                             n.active ? "bg-card font-medium shadow-[0_1px_2px_rgba(0,0,0,0.05)]"
                                      : n.area === area ? "text-foreground hover:bg-card/60"
                                                        : "text-muted-foreground hover:bg-card/60")}>
              <n.icon className="h-4 w-4" aria-hidden /> {n.label}
            </a>
          ))}
        </nav>
        <div className="mx-1 mt-5 border-t border-foreground/15" aria-hidden />
        <div className="mt-4 flex items-start gap-2.5 px-2.5 text-sm">
          <UserRound className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" aria-hidden />
          <div className="min-w-0">
            <div className="truncate font-medium">{staff.name}</div>
            <div className="text-xs text-muted-foreground">{staff.roles.map(words).join(", ")}</div>
          </div>
        </div>
      </aside>

      <main className="min-w-0 flex-1 px-5 py-6 md:px-10 md:py-8">
        <div className="mx-auto max-w-7xl">
          {route.screen === "queue" && <Queue />}
          {route.screen === "approvals" && <Approvals staff={staff} />}
          {route.screen === "ticket" && <TicketView ticketKey={route.key} />}
          {route.screen === "analytics" &&
            (canSeeMetrics ? <Analytics /> : <p className="text-sm">The analytics are for managers and support leads.</p>)}
        </div>
      </main>
    </div>
  );
}
