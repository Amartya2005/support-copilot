"""The manager dashboard's numbers, read from the views in the `metrics` schema.

Tickets are counted by the day they were created (a cohort): a ticket opened on Monday and
resolved on Wednesday counts on Monday, so a day's rates settle as its tickets finish.
Approvals, escalations, node timings and grounding checks count on the day they happened.

The ten metrics, from the design:
  auto_resolution_rate   finished with no person's action ÷ all finished
  reopen_rate_7d         auto-resolutions the customer reopened within 7 days
  handling_time          created → resolved/closed, p50 and p90; auto vs assisted vs escalated
  time_to_escalation     created → first escalation, p50 and p90
  approval_wait          request → decision, by role
  stage_time             average (and p50/p90) per graph node
  exceptions             escalations by reason code
  unauthorised_actions   executed actions without a matching allow or approval: must be 0
  first_grounding_pass   first drafts that passed the grounding check ÷ first drafts
  cost_per_resolved      notional model cost (GPU time; hosted-API equivalent) ÷ finished
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Literal

from psycopg import AsyncConnection, sql

Dimension = Literal["day", "category", "tier"]

_P = "percentile_cont({q}) WITHIN GROUP (ORDER BY {col})"


def _pct(col: str, q: float) -> str:
    return _P.format(q=q, col=col)


def _ratio(num: Any, den: Any, digits: int = 4) -> float | None:
    return round(float(num) / float(den), digits) if den else None


def _num(value: Any, digits: int = 2) -> float | None:
    return None if value is None else round(float(value), digits)


async def _one(conn: AsyncConnection, query: str, params: dict) -> dict:
    cur = await conn.execute(query, params)
    return await cur.fetchone() or {}


async def _all(conn: AsyncConnection, query: str | sql.Composed, params: dict) -> list[dict]:
    cur = await conn.execute(query, params)
    return await cur.fetchall()


async def dashboard(conn: AsyncConnection, *, start: date, end: date) -> dict[str, Any]:
    """Everything the analytics screen shows, for tickets created from start to end
    (both inclusive)."""
    w = {"start": start, "end": end}
    tickets = await _one(conn, f"""
        SELECT count(*) AS tickets,
               count(*) FILTER (WHERE finished) AS finished,
               count(*) FILTER (WHERE auto_resolved) AS auto_resolved,
               count(*) FILTER (WHERE escalated) AS escalated,
               sum(gpu_cost_usd) FILTER (WHERE finished) AS gpu_cost,
               sum(api_cost_usd) FILTER (WHERE finished) AS api_cost,
               sum(input_tokens + output_tokens) FILTER (WHERE finished) AS tokens,
               sum(compute_ms) FILTER (WHERE finished) AS compute_ms,
               sum(gpu_cost_usd) AS gpu_cost_all,
               {_pct('seconds_to_escalation', 0.5)} AS esc_p50,
               {_pct('seconds_to_escalation', 0.9)} AS esc_p90
          FROM metrics.ticket_facts WHERE day BETWEEN %(start)s AND %(end)s""", w)
    handling = await _all(conn, f"""
        SELECT CASE WHEN auto_resolved THEN 'auto' WHEN escalated THEN 'escalated'
                    ELSE 'assisted' END AS path,
               count(*) AS n,
               {_pct('handling_seconds', 0.5)} AS p50,
               {_pct('handling_seconds', 0.9)} AS p90
          FROM metrics.ticket_facts
         WHERE finished AND day BETWEEN %(start)s AND %(end)s
         GROUP BY 1 ORDER BY 1""", w)
    reopen = await _one(conn, """
        SELECT count(*) AS n, count(*) FILTER (WHERE reopened_within_7d) AS reopened,
               count(*) FILTER (WHERE NOT window_closed) AS still_open
          FROM metrics.auto_resolutions WHERE day BETWEEN %(start)s AND %(end)s""", w)
    approvals = await _all(conn, f"""
        SELECT required_role AS role,
               count(*) FILTER (WHERE decided) AS decided,
               count(*) FILTER (WHERE NOT decided) AS pending,
               avg(wait_seconds) FILTER (WHERE decided) AS avg,
               {_pct('wait_seconds', 0.5)} FILTER (WHERE decided) AS p50,
               {_pct('wait_seconds', 0.9)} FILTER (WHERE decided) AS p90,
               max(wait_seconds) FILTER (WHERE NOT decided) AS oldest_pending
          FROM metrics.approval_waits WHERE day BETWEEN %(start)s AND %(end)s
         GROUP BY 1 ORDER BY 1""", w)
    stages = await _all(conn, f"""
        SELECT node, count(*) AS n, avg(duration_ms) AS avg,
               {_pct('duration_ms', 0.5)} AS p50, {_pct('duration_ms', 0.9)} AS p90
          FROM metrics.stage_times WHERE day BETWEEN %(start)s AND %(end)s
         GROUP BY 1 ORDER BY avg(duration_ms) DESC""", w)
    exceptions = await _all(conn, """
        SELECT code, count(*) AS n, count(DISTINCT ticket_id) AS tickets
          FROM metrics.exceptions WHERE day BETWEEN %(start)s AND %(end)s
         GROUP BY 1 ORDER BY 2 DESC, 1""", w)
    grounding = await _one(conn, """
        SELECT count(*) AS n, count(*) FILTER (WHERE passed) AS passed
          FROM metrics.first_grounding WHERE day BETWEEN %(start)s AND %(end)s""", w)
    unauthorised = await _one(conn, """
        SELECT count(*) FILTER (WHERE (created_at AT TIME ZONE 'UTC')::date
                                      BETWEEN %(start)s AND %(end)s) AS in_window,
               count(*) AS all_time
          FROM metrics.unauthorised_actions""", w)

    finished = tickets.get("finished") or 0
    return {
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "tickets": tickets.get("tickets") or 0,
        "finished": finished,
        "auto_resolution_rate": _ratio(tickets.get("auto_resolved") or 0, finished),
        "auto_resolved": tickets.get("auto_resolved") or 0,
        "escalated": tickets.get("escalated") or 0,
        "reopen_rate_7d": _ratio(reopen.get("reopened") or 0, reopen.get("n") or 0),
        "auto_resolutions": reopen.get("n") or 0,
        "reopen_window_open": reopen.get("still_open") or 0,
        "handling_time": [{"path": h["path"], "n": h["n"], "p50_seconds": _num(h["p50"], 1),
                           "p90_seconds": _num(h["p90"], 1)} for h in handling],
        "time_to_escalation": {"p50_seconds": _num(tickets.get("esc_p50"), 1),
                               "p90_seconds": _num(tickets.get("esc_p90"), 1)},
        "approval_wait": [{"role": a["role"], "decided": a["decided"], "pending": a["pending"],
                           "avg_seconds": _num(a["avg"], 1), "p50_seconds": _num(a["p50"], 1),
                           "p90_seconds": _num(a["p90"], 1),
                           "oldest_pending_seconds": _num(a["oldest_pending"], 1)}
                          for a in approvals],
        "stage_time": [{"node": s["node"], "n": s["n"], "avg_ms": _num(s["avg"], 1),
                        "p50_ms": _num(s["p50"], 1), "p90_ms": _num(s["p90"], 1)} for s in stages],
        "exceptions": [{"code": e["code"], "n": e["n"], "tickets": e["tickets"]} for e in exceptions],
        "unauthorised_actions": {"in_window": unauthorised.get("in_window") or 0,
                                 "all_time": unauthorised.get("all_time") or 0},
        "first_grounding_pass_rate": _ratio(grounding.get("passed") or 0, grounding.get("n") or 0),
        "first_drafts": grounding.get("n") or 0,
        "cost": {
            "per_resolved_gpu_usd": _ratio(tickets.get("gpu_cost") or 0, finished, 10),
            "per_resolved_api_equivalent_usd": _ratio(tickets.get("api_cost") or 0, finished, 10),
            "tokens_per_resolved": _num(_ratio(tickets.get("tokens") or 0, finished), 0),
            "gpu_seconds_per_resolved": _num(
                _ratio((tickets.get("compute_ms") or 0) / 1000, finished), 2),
            "total_gpu_usd": _num(tickets.get("gpu_cost_all") or 0, 8),
        },
        "by_day": await breakdown(conn, "day", start=start, end=end),
        "by_category": await breakdown(conn, "category", start=start, end=end),
        "by_tier": await breakdown(conn, "tier", start=start, end=end),
    }


async def breakdown(conn: AsyncConnection, by: Dimension, *, start: date,
                    end: date) -> list[dict[str, Any]]:
    """The ticket metrics grouped by day, category or tier. Days with no tickets are included
    in the daily breakdown, so a chart's axis has no gaps."""
    if by not in ("day", "category", "tier"):
        raise ValueError(by)
    col = sql.Identifier(by)
    rows = await _all(conn, sql.SQL("""
        WITH f AS (SELECT * FROM metrics.ticket_facts WHERE day BETWEEN %(start)s AND %(end)s),
             r AS (SELECT f.{col} AS key, count(*) AS n,
                          count(*) FILTER (WHERE a.reopened_within_7d) AS reopened
                     FROM metrics.auto_resolutions a JOIN f ON f.ticket_id = a.ticket_id
                    GROUP BY 1)
        SELECT f.{col}::text AS key,
               count(*) AS tickets,
               count(*) FILTER (WHERE finished) AS finished,
               count(*) FILTER (WHERE auto_resolved) AS auto_resolved,
               count(*) FILTER (WHERE escalated) AS escalated,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY handling_seconds) AS handling_p50,
               percentile_cont(0.9) WITHIN GROUP (ORDER BY handling_seconds) AS handling_p90,
               sum(gpu_cost_usd) FILTER (WHERE finished) AS gpu_cost,
               sum(api_cost_usd) FILTER (WHERE finished) AS api_cost,
               max(r.n) AS auto_resolutions, max(r.reopened) AS reopened
          FROM f LEFT JOIN r ON r.key = f.{col}
         GROUP BY f.{col} ORDER BY 1""").format(col=col), {"start": start, "end": end})
    out = [{"key": r["key"], "tickets": r["tickets"], "finished": r["finished"],
            "auto_resolved": r["auto_resolved"], "escalated": r["escalated"],
            "auto_resolution_rate": _ratio(r["auto_resolved"], r["finished"]),
            "reopen_rate_7d": _ratio(r["reopened"] or 0, r["auto_resolutions"] or 0),
            "handling_p50_seconds": _num(r["handling_p50"], 1),
            "handling_p90_seconds": _num(r["handling_p90"], 1),
            "cost_per_resolved_gpu_usd": _ratio(r["gpu_cost"] or 0, r["finished"], 10),
            "cost_per_resolved_api_equivalent_usd": _ratio(r["api_cost"] or 0, r["finished"], 10)}
           for r in rows]
    if by == "day":
        have = {r["key"]: r for r in out}
        out, day = [], start
        while day <= end:
            key = day.isoformat()
            out.append(have.get(key) or {"key": key, "tickets": 0, "finished": 0,
                                         "auto_resolved": 0, "escalated": 0,
                                         "auto_resolution_rate": None, "reopen_rate_7d": None,
                                         "handling_p50_seconds": None, "handling_p90_seconds": None,
                                         "cost_per_resolved_gpu_usd": None,
                                         "cost_per_resolved_api_equivalent_usd": None})
            day += timedelta(days=1)
    return out


# The live queue -------------------------------------------------------------------------------

OPEN_STATUSES = ("received", "processing", "awaiting_approval", "draft_ready", "escalated",
                 "awaiting_customer")


async def live_queue(conn: AsyncConnection, *, limit: int = 500) -> dict[str, Any]:
    """Open tickets by stage, most urgent SLA first. The console counts the SLA down itself
    from sla_due_at, so it does not need to poll."""
    rows = await _all(conn, """
        SELECT t.id, t.ref, t.status, t.channel, t.tier, t.priority, t.queue, t.owner, t.subject,
               t.created_at, t.updated_at, t.sla_started_at, t.sla_due_at, t.sla_stage,
               t.sla_breached_at, t.escalation_reason,
               (SELECT count(*) FROM support.approvals a
                 WHERE a.ticket_id = t.id AND a.status = 'pending') AS pending_approvals,
               (SELECT i.category FROM support.issues i WHERE i.ticket_id = t.id
                 ORDER BY i.id DESC LIMIT 1) AS category
          FROM support.tickets t
         WHERE t.status = ANY (%(open)s)
         ORDER BY t.sla_due_at, t.id LIMIT %(limit)s""",
                      {"open": list(OPEN_STATUSES), "limit": limit})
    now = await _one(conn, "SELECT now() AS now", {})
    counts: dict[str, int] = dict.fromkeys(OPEN_STATUSES, 0)
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"server_time": now["now"], "counts": counts, "tickets": rows}
