"""Writing to and checking the append-only audit trail.

Always call `record` on the same connection, inside the same transaction, as the change it
describes. Sequence numbers and hashes are assigned by the database trigger.
"""

from __future__ import annotations

from typing import Any, Literal

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from copilot import tracing

ActorType = Literal["system", "node", "person"]
EventType = Literal[
    "received", "message_received", "classified", "context_fetched", "retrieved", "drafted", "proposed",
    "grounding_checked", "policy_decided", "approval_requested", "approved", "rejected", "edited",
    "approval_expired", "executed", "retried", "fallback_used", "escalated", "replied", "resolved",
    "follow_up_scheduled",
    "reopened", "closed", "integrity_checked", "delivered", "delivery_failed", "sla_warning",
    "sla_breached", "follow_up_done",
]


async def record(
    conn: AsyncConnection,
    *,
    ticket_id: int | None,
    actor_type: ActorType,
    actor_id: str,
    event_type: EventType,
    payload: dict[str, Any] | None = None,
    trace_id: str | None = None,
) -> dict:
    """Append one event and return its id, sequence number and hash. Inside a traced run the
    event carries the Langfuse trace id, so the console can link the two."""
    if trace_id is None:
        trace_id = tracing.current_trace_id()
    cur = await conn.execute(
        """
        INSERT INTO audit.events (ticket_id, actor_type, actor_id, event_type, payload, trace_id)
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING id, chain_key, seq, hash
        """,
        [ticket_id, actor_type, actor_id, event_type, Jsonb(payload or {}), trace_id],
    )
    return await cur.fetchone()


async def verify_chain(conn: AsyncConnection, chain_key: str) -> list[dict]:
    cur = await conn.execute("SELECT seq, problem FROM audit.verify_chain(%s)", [chain_key])
    return await cur.fetchall()


async def verify_all_chains(conn: AsyncConnection) -> dict[str, Any]:
    """Re-walk every chain. Any direct edit in the database shows up as a broken chain."""
    cur = await conn.execute("SELECT DISTINCT chain_key FROM audit.events ORDER BY chain_key")
    keys = [r["chain_key"] for r in await cur.fetchall()]
    broken = []
    for key in keys:
        for problem in await verify_chain(conn, key):
            broken.append({"chain_key": key, **problem})
    return {"chains_checked": len(keys), "broken": broken, "ok": not broken}
