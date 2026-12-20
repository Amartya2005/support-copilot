import type { EChartsCoreOption } from "echarts/core";
import { useMemo, useState } from "react";

import { Chart, axisStyle, baseOption, useChartTheme, type ChartTheme } from "@/components/Chart";
import { PageHeader, Stat } from "@/components/layout";
import { StatusMark } from "@/components/status";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Segmented } from "@/components/ui/segmented";
import { TBody, TD, TH, THead, TR, Table } from "@/components/ui/table";
import { api, type Breakdown, type Metrics } from "@/lib/api";
import { duration, int, ms, pct, usd, words } from "@/lib/format";
import { useLive } from "@/lib/live";

export function Analytics() {
  const [days, setDays] = useState(30);
  // Metrics move slowly: reload on a ticket event at most every 300 ms (useLive folds bursts).
  const { data, error } = useLive(() => api<Metrics>(`/v1/metrics?days=${days}`), (e) => e.kind === "ticket", [days]);
  const theme = useChartTheme();

  return (
    <div className="flex flex-col gap-6">
      <PageHeader title="Analytics"
                  description={<>Tickets created {data ? `${data.window.start} to ${data.window.end}` : "…"} (UTC days).
                    {data && ` ${int(data.tickets)} tickets, ${int(data.finished)} finished.`}</>}
                  actions={<Segmented label="Date range" value={days} onChange={setDays}
                                      options={[{ value: 7, label: "7 days" }, { value: 30, label: "30 days" },
                                                { value: 90, label: "90 days" }]} />} />
      {error && <p role="alert" className="text-sm text-critical">{error}</p>}
      {data && <Dashboard m={data} theme={theme} />}
    </div>
  );
}

function Dashboard({ m, theme }: { m: Metrics; theme: ChartTheme }) {
  const unauthorised = m.unauthorised_actions.all_time;
  return (
    <>
      <Card>
        <CardHeader><CardTitle>Headline numbers</CardTitle></CardHeader>
        <CardContent className="grid grid-cols-2 gap-x-6 gap-y-5 md:grid-cols-3 xl:grid-cols-6">
          <Stat tone="accent" label="Auto-resolution rate" value={pct(m.auto_resolution_rate)}
                note={`${int(m.auto_resolved)} of ${int(m.finished)} finished, no person involved`} />
          <Stat label="Reopened within 7 days" value={pct(m.reopen_rate_7d, 1)}
                note={`of ${int(m.auto_resolutions)} auto-resolutions` +
                      (m.reopen_window_open ? ` (${m.reopen_window_open} still in their window)` : "")} />
          <Stat label="First-time grounding pass" value={pct(m.first_grounding_pass_rate)}
                note={`of ${int(m.first_drafts)} first drafts`} />
          <Stat label="Unauthorised actions" value={String(unauthorised)}
                note={unauthorised === 0 ? <StatusMark severity="good">Must be 0: it is</StatusMark>
                                         : <StatusMark severity="critical">Must be 0: investigate now</StatusMark>} />
          <Stat label="Cost per resolved ticket" value={usd(m.cost.per_resolved_gpu_usd)}
                note={`GPU time, ${m.cost.gpu_seconds_per_resolved ?? "–"} s; hosted API ≈ ${usd(m.cost.per_resolved_api_equivalent_usd)}`} />
          <Stat label="Time to escalation" value={duration(m.time_to_escalation.p50_seconds)}
                note={`median; p90 ${duration(m.time_to_escalation.p90_seconds)}`} />
        </CardContent>
      </Card>

      <div className="grid gap-4 lg:grid-cols-2">
        <ChartCard title="Tickets per day" description="By the day the ticket was created."
                   chart={<Chart label="Tickets per day" option={ticketsPerDay(m.by_day, theme)} />}
                   table={<BreakdownTable rows={m.by_day} keyLabel="Day" />} />
        <ChartCard title="Auto-resolution rate per day" description="Finished with no person's action ÷ all finished."
                   chart={<Chart label="Auto-resolution rate per day" option={ratePerDay(m.by_day, theme)} />}
                   table={<BreakdownTable rows={m.by_day} keyLabel="Day" />} />
        <ChartCard title="Time per stage" description="Average per graph node; hover for median and p90."
                   chart={<Chart label="Average time per graph node" height={Math.max(200, m.stage_time.length * 26 + 40)}
                                 option={hbar(m.stage_time.map((s) => ({ name: s.node, value: s.avg_ms ?? 0,
                                   extra: `median ${ms(s.p50_ms)} · p90 ${ms(s.p90_ms)} · ${s.n} runs` })), theme, ms)} />}
                   table={<SimpleTable head={["Node", "Avg", "Median", "p90", "Runs"]}
                                       rows={m.stage_time.map((s) => [s.node, ms(s.avg_ms), ms(s.p50_ms), ms(s.p90_ms), int(s.n)])} />} />
        <ChartCard title="Exception reasons" description="Why tickets went to a person."
                   chart={m.exceptions.length ? <Chart label="Escalations by reason" height={Math.max(160, m.exceptions.length * 26 + 40)}
                                 option={hbar(m.exceptions.map((e) => ({ name: words(e.code), value: e.n,
                                   extra: `${e.tickets} tickets` })), theme, int)} />
                                 : <Empty>No escalations in this period.</Empty>}
                   table={<SimpleTable head={["Reason", "Escalations", "Tickets"]}
                                       rows={m.exceptions.map((e) => [words(e.code), int(e.n), int(e.tickets)])} />} />
        <ChartCard title="Approval wait by role" description="Request to decision, median; hover for p90."
                   chart={m.approval_wait.length ? <Chart label="Median approval wait by role" height={Math.max(160, m.approval_wait.length * 30 + 40)}
                                 option={hbar(m.approval_wait.map((a) => ({ name: words(a.role), value: a.p50_seconds,
                                   extra: `p90 ${duration(a.p90_seconds)} · ${a.decided} decided · ${a.pending} pending` })), theme,
                                   (v) => v == null ? "none decided yet" : duration(v))} />
                                 : <Empty>No approvals in this period.</Empty>}
                   table={<SimpleTable head={["Role", "Median", "p90", "Decided", "Pending", "Oldest pending"]}
                                       rows={m.approval_wait.map((a) => [words(a.role), duration(a.p50_seconds), duration(a.p90_seconds),
                                                                         int(a.decided), int(a.pending), duration(a.oldest_pending_seconds)])} />} />
        <Card>
          <CardHeader>
            <CardTitle>Handling time</CardTitle>
            <CardDescription>Created to resolved or closed. Auto: no person; assisted: a person reviewed or approved; escalated: handed over.</CardDescription>
          </CardHeader>
          <CardContent className="flex flex-col gap-4">
            <PathBar rows={m.handling_time} />
            <SimpleTable head={["Path", "Tickets", "Median", "p90"]}
                         rows={m.handling_time.map((h) => [h.path, int(h.n), duration(h.p50_seconds), duration(h.p90_seconds)])} />
          </CardContent>
        </Card>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader><CardTitle>By category</CardTitle></CardHeader>
          <CardContent><BreakdownTable rows={m.by_category} keyLabel="Category" /></CardContent>
        </Card>
        <Card>
          <CardHeader><CardTitle>By tier</CardTitle></CardHeader>
          <CardContent><BreakdownTable rows={m.by_tier} keyLabel="Tier" /></CardContent>
        </Card>
      </div>
    </>
  );
}

// How finished tickets were handled: yellow for no person at all, greys for the rest.
const PATHS = [
  { path: "auto", label: "Auto", fill: "bg-accent", tone: "accent" as const },
  { path: "assisted", label: "Assisted", fill: "bg-neutral-light", tone: "light" as const },
  { path: "escalated", label: "Escalated", fill: "bg-neutral-dark", tone: "dark" as const },
];

function PathBar({ rows }: { rows: Metrics["handling_time"] }) {
  const parts = PATHS.map((p) => ({ ...p, n: rows.find((r) => r.path === p.path)?.n ?? 0 }));
  const total = parts.reduce((sum, p) => sum + p.n, 0);
  if (!total) return null;
  return (
    <div className="flex flex-col gap-3">
      <div className="grid grid-cols-3 gap-4">
        {parts.map((p) => <Stat key={p.path} tone={p.tone} value={pct(p.n / total)} label={`${p.label} · ${int(p.n)}`} />)}
      </div>
      <div className="flex h-6 gap-[2px] overflow-hidden rounded-sm bg-muted" role="img"
           aria-label={parts.map((p) => `${p.label}: ${p.n} of ${total}`).join(", ")}>
        {parts.filter((p) => p.n > 0).map((p) => (
          <div key={p.path} className={p.fill} style={{ flexGrow: p.n, flexBasis: 0 }} title={`${p.label}: ${p.n} of ${total}`} />
        ))}
      </div>
    </div>
  );
}

function ChartCard({ title, description, chart, table }:
  { title: string; description: string; chart: React.ReactNode; table: React.ReactNode }) {
  const [view, setView] = useState<"chart" | "table">("chart");
  return (
    <Card>
      <CardHeader className="flex-row items-start justify-between gap-2">
        <div className="flex flex-col gap-1">
          <CardTitle>{title}</CardTitle>
          <CardDescription>{description}</CardDescription>
        </div>
        <Segmented label={`${title}: view`} value={view} onChange={setView}
                   options={[{ value: "chart", label: "Chart" }, { value: "table", label: "Table" }]} />
      </CardHeader>
      <CardContent>{view === "chart" ? chart : table}</CardContent>
    </Card>
  );
}

function Empty({ children }: { children: React.ReactNode }) {
  return <p className="py-10 text-center text-sm text-muted-foreground">{children}</p>;
}

function SimpleTable({ head, rows }: { head: string[]; rows: (string | number)[][] }) {
  if (!rows.length) return <Empty>No data in this period.</Empty>;
  return (
    <Table>
      <THead><TR>{head.map((h, i) => <TH key={h} className={i ? "text-right" : ""}>{h}</TH>)}</TR></THead>
      <TBody>
        {rows.map((r, i) => (
          <TR key={i}>{r.map((c, j) => <TD key={j} className={j ? "text-right" : ""}>{c}</TD>)}</TR>
        ))}
      </TBody>
    </Table>
  );
}

function BreakdownTable({ rows, keyLabel }: { rows: Breakdown[]; keyLabel: string }) {
  const shown = useMemo(() => rows.filter((r) => r.tickets > 0), [rows]);
  return (
    <SimpleTable
      head={[keyLabel, "Tickets", "Finished", "Auto rate", "Reopen 7d", "Median handling", "Cost / resolved"]}
      rows={shown.map((r) => [words(r.key), int(r.tickets), int(r.finished), pct(r.auto_resolution_rate),
                              pct(r.reopen_rate_7d), duration(r.handling_p50_seconds), usd(r.cost_per_resolved_gpu_usd)])} />
  );
}

// Chart options ---------------------------------------------------------------------------------
// One series each, so no legend; the title names it. Thin bars with 4px rounded data ends,
// a 2px line with 8px markers, a recessive grid, and a tooltip on every mark.

function shortDay(iso: string) {
  return new Date(`${iso}T00:00:00Z`).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
}

function ticketsPerDay(rows: Breakdown[], t: ChartTheme): EChartsCoreOption {
  return {
    ...baseOption(t),
    grid: { left: 36, right: 12, top: 12, bottom: 28 },
    tooltip: {
      ...(baseOption(t).tooltip as object),
      trigger: "axis",
      axisPointer: { type: "shadow", shadowStyle: { color: t.grid, opacity: 0.5 } },
      formatter: (p: { dataIndex: number }[]) => {
        const r = rows[p[0].dataIndex];
        return `<b>${shortDay(r.key)}</b><br/>${r.tickets} tickets · ${r.finished} finished · ${r.auto_resolved} auto-resolved`;
      },
    },
    xAxis: { type: "category", data: rows.map((r) => shortDay(r.key)), ...axisStyle(t), splitLine: { show: false } },
    yAxis: { type: "value", minInterval: 1, ...axisStyle(t), axisLine: { show: false } },
    series: [{
      type: "bar", data: rows.map((r) => r.tickets), barMaxWidth: 18, barCategoryGap: "30%",
      itemStyle: { color: t.series1, borderRadius: [4, 4, 0, 0] },
      emphasis: { itemStyle: { opacity: 0.85 } },
    }],
  };
}

function ratePerDay(rows: Breakdown[], t: ChartTheme): EChartsCoreOption {
  return {
    ...baseOption(t),
    grid: { left: 44, right: 12, top: 12, bottom: 28 },
    tooltip: {
      ...(baseOption(t).tooltip as object),
      trigger: "axis",
      axisPointer: { type: "line", lineStyle: { color: t.textSecondary, type: "dashed" } },
      formatter: (p: { dataIndex: number }[]) => {
        const r = rows[p[0].dataIndex];
        return `<b>${shortDay(r.key)}</b><br/>${pct(r.auto_resolution_rate)} auto-resolved` +
               `<br/>${r.auto_resolved} of ${r.finished} finished`;
      },
    },
    xAxis: { type: "category", data: rows.map((r) => shortDay(r.key)), boundaryGap: false, ...axisStyle(t), splitLine: { show: false } },
    yAxis: { type: "value", min: 0, max: 1, ...axisStyle(t), axisLine: { show: false },
             axisLabel: { ...axisStyle(t).axisLabel, formatter: (v: number) => `${Math.round(v * 100)}%` } },
    series: [{
      type: "line", data: rows.map((r) => r.auto_resolution_rate), connectNulls: false,
      lineStyle: { width: 2, color: t.series1 }, itemStyle: { color: t.series1, borderColor: t.surface, borderWidth: 2 },
      symbol: "circle", symbolSize: 8, showSymbol: rows.length <= 31,
    }],
  };
}

type HBarDatum = { name: string; value: number | null; extra: string };

function hbar(data: HBarDatum[], t: ChartTheme, fmt: (v: number | null) => string): EChartsCoreOption {
  const rows = [...data].reverse();   // largest on top
  // Room for the longest category name. ECharts measures labels before the web font is in
  // place, so its own containLabel comes up a few pixels short and clips the first letters.
  const longest = Math.max(...rows.map((d) => d.name.length), 4);
  return {
    ...baseOption(t),
    grid: { left: Math.min(170, Math.ceil(longest * 6.6) + 12), right: 56, top: 8, bottom: 8,
            outerBoundsMode: "none" },
    tooltip: {
      ...(baseOption(t).tooltip as object),
      trigger: "item",
      formatter: (p: { dataIndex: number }) => {
        const d = rows[p.dataIndex];
        return `<b>${d.name}</b><br/>${fmt(d.value)}<br/><span style="opacity:.7">${d.extra}</span>`;
      },
    },
    xAxis: { type: "value", ...axisStyle(t), axisLabel: { show: false }, splitLine: { show: false }, axisLine: { show: false } },
    yAxis: { type: "category", data: rows.map((d) => d.name), ...axisStyle(t),
             axisLabel: { color: t.text, fontSize: 11, width: 160, overflow: "truncate" },
             axisLine: { show: false } },
    series: [{
      type: "bar", data: rows.map((d) => d.value ?? 0), barMaxWidth: 14, barCategoryGap: "35%",
      itemStyle: { color: t.series1, borderRadius: [0, 4, 4, 0] },
      label: { show: true, position: "right", color: t.textSecondary, fontSize: 11, formatter: (p: { dataIndex: number }) => fmt(rows[p.dataIndex].value) },
    }],
  };
}
