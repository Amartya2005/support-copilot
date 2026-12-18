"""The audit trail is append-only, hash-chained per ticket, and tamper-evident."""

from __future__ import annotations

import asyncio

import psycopg
import pytest
from psycopg.rows import dict_row

from copilot import audit


def _ticket(conn: psycopg.Connection) -> int:
    return conn.execute(
        "INSERT INTO support.tickets (channel, contact_email, tier_source, sla_due_at) "
        "VALUES ('web_form', 'audit@test.example', 'not_found', now()) RETURNING id"
    ).fetchone()["id"]


def _event(conn: psycopg.Connection, ticket_id: int | None, event_type: str = "classified",
           payload: str = '{"k": 1}') -> dict:
    return conn.execute(
        "INSERT INTO audit.events (ticket_id, actor_type, actor_id, event_type, payload) "
        "VALUES (%s, 'node', 'test', %s, %s) RETURNING seq, prev_hash, hash, chain_key",
        [ticket_id, event_type, payload]).fetchone()


def _problems(conn: psycopg.Connection, chain_key: str) -> list[dict]:
    return conn.execute("SELECT * FROM audit.verify_chain(%s)", [chain_key]).fetchall()


def test_events_form_a_hash_chain_per_ticket(app_conn):
    t1, t2 = _ticket(app_conn), _ticket(app_conn)
    a = _event(app_conn, t1, "received")
    b = _event(app_conn, t1)
    other = _event(app_conn, t2, "received")
    c = _event(app_conn, t1)

    assert (a["seq"], b["seq"], c["seq"]) == (1, 2, 3)
    assert other["seq"] == 1, "each ticket has its own chain"
    assert a["prev_hash"] is None
    assert b["prev_hash"] == a["hash"] and c["prev_hash"] == b["hash"]
    assert a["chain_key"] == f"ticket:{t1}"
    assert _problems(app_conn, f"ticket:{t1}") == []


def test_app_supplied_seq_and_hash_are_ignored(app_conn):
    t = _ticket(app_conn)
    row = app_conn.execute(
        "INSERT INTO audit.events (ticket_id, actor_type, actor_id, event_type, seq, hash, prev_hash) "
        "VALUES (%s, 'node', 'forger', 'received', 99, 'forged', 'forged') RETURNING seq, hash, prev_hash",
        [t]).fetchone()
    assert row["seq"] == 1 and row["hash"] != "forged" and row["prev_hash"] is None


@pytest.mark.parametrize("statement", [
    "UPDATE audit.events SET payload = '{}'",
    "DELETE FROM audit.events",
    "TRUNCATE audit.events",
])
def test_app_role_cannot_rewrite_history(app_conn, statement):
    _event(app_conn, _ticket(app_conn))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app_conn.execute(statement)


@pytest.mark.parametrize("statement", [
    "UPDATE audit.events SET payload = '{}'",
    "DELETE FROM audit.events",
    "TRUNCATE audit.events",
])
def test_trigger_blocks_even_the_owner(owner, app_conn, statement):
    _event(app_conn, _ticket(app_conn))
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
        owner.execute(statement)


def test_direct_database_edit_breaks_the_chain(owner, app_conn):
    t = _ticket(app_conn)
    for _ in range(3):
        _event(app_conn, t)
    # A DBA bypasses the trigger and quietly edits the middle event.
    with owner.transaction():
        owner.execute("ALTER TABLE audit.events DISABLE TRIGGER events_no_update_delete")
        owner.execute("UPDATE audit.events SET payload = '{\"k\": 2}' "
                      "WHERE ticket_id = %s AND seq = 2", [t])
        owner.execute("ALTER TABLE audit.events ENABLE TRIGGER events_no_update_delete")

    problems = _problems(app_conn, f"ticket:{t}")
    assert problems == [{"seq": 2, "problem": "hash does not match event contents"}]


def test_deleting_a_middle_event_is_detected(owner, app_conn):
    t = _ticket(app_conn)
    for _ in range(3):
        _event(app_conn, t)
    with owner.transaction():
        owner.execute("ALTER TABLE audit.events DISABLE TRIGGER events_no_update_delete")
        owner.execute("DELETE FROM audit.events WHERE ticket_id = %s AND seq = 2", [t])
        owner.execute("ALTER TABLE audit.events ENABLE TRIGGER events_no_update_delete")
    problems = {p["problem"] for p in _problems(app_conn, f"ticket:{t}")}
    assert "sequence gap: expected 2" in problems
    assert "prev_hash does not match the previous event" in problems


async def test_concurrent_appends_never_share_a_sequence_number(settings, app_conn):
    t = _ticket(app_conn)

    async def append() -> None:
        async with await psycopg.AsyncConnection.connect(
            settings.database_url, row_factory=dict_row, autocommit=True
        ) as conn:
            await audit.record(conn, ticket_id=t, actor_type="node", actor_id="race",
                               event_type="retried")

    await asyncio.gather(*(append() for _ in range(25)))
    seqs = [r["seq"] for r in app_conn.execute(
        "SELECT seq FROM audit.events WHERE ticket_id = %s ORDER BY seq", [t])]
    assert seqs == list(range(1, 26))
    assert _problems(app_conn, f"ticket:{t}") == []


async def test_events_roll_back_with_their_transaction(settings, app_conn):
    t = _ticket(app_conn)
    async with await psycopg.AsyncConnection.connect(settings.database_url,
                                                     row_factory=dict_row) as conn:
        with pytest.raises(RuntimeError):
            async with conn.transaction():
                await audit.record(conn, ticket_id=t, actor_type="node", actor_id="x",
                                   event_type="executed")
                raise RuntimeError("the change failed")
    assert app_conn.execute("SELECT count(*) AS n FROM audit.events WHERE ticket_id = %s",
                            [t]).fetchone()["n"] == 0


async def test_nightly_verifier_records_its_result(settings, app_conn):
    from copilot.worker.tasks import verify_audit_chains

    _event(app_conn, _ticket(app_conn))
    result = await verify_audit_chains.func(timestamp=0)
    assert result["chains_checked"] >= 1
    row = app_conn.execute(
        "SELECT * FROM audit.events WHERE chain_key = 'system' AND event_type = 'integrity_checked' "
        "ORDER BY seq DESC LIMIT 1").fetchone()
    assert row["payload"]["chains_checked"] == result["chains_checked"]
    # Chains broken on purpose by the tamper tests above are reported; untouched ones are not.
    for broken in result["broken"]:
        assert broken["chain_key"].startswith("ticket:")
