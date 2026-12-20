"""Milestone 5 worker tasks, called the way the worker calls them: delivery with its last-attempt
hand-over, the SLA check and the inbox poller."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from copilot.worker import tasks
from tests.conftest import unique_email
from tests.fakes import FakeMailer
from tests.test_graph import new_ticket, ticket


@pytest.fixture
async def worker(settings):
    """The worker's shared resources, built in this test's event loop with a fake SMTP relay."""
    tasks._shared.clear()
    shared = await tasks._resources()
    shared["mailer"] = FakeMailer()
    yield shared
    await shared["adapters"].aclose()
    await shared["pool"].close()
    tasks._shared.clear()


def context(attempts: int):
    return SimpleNamespace(job=SimpleNamespace(attempts=attempts))


async def test_delivery_retries_then_hands_over_on_the_last_attempt(api, worker, app_conn):
    tid = await new_ticket(api, email=unique_email())
    mid = (await api.post(f"/v1/tickets/{tid}/reply", json={"body": "Here you go.", "resolve": True})
           ).json()["message_id"]
    worker["mailer"].fail = 2

    with pytest.raises(ConnectionRefusedError):
        await tasks.deliver_message.func(context(0), message_id=mid)
    assert ticket(app_conn, tid)["status"] == "resolved", "an early failure just retries"

    with pytest.raises(ConnectionRefusedError):
        await tasks.deliver_message.func(context(tasks.DELIVERY_ATTEMPTS - 1), message_id=mid)
    t = ticket(app_conn, tid)
    assert t["status"] == "escalated" and t["queue"] == "triage"
    msg = app_conn.execute("SELECT * FROM support.messages WHERE id = %s", [mid]).fetchone()
    assert msg["delivery_status"] == "failed" and msg["delivery_attempts"] == 2


async def test_delivery_succeeds(api, worker, app_conn):
    tid = await new_ticket(api, email=unique_email())
    mid = (await api.post(f"/v1/tickets/{tid}/reply", json={"body": "Here you go."})).json()["message_id"]
    assert await tasks.deliver_message.func(context(0), message_id=mid) == "sent"
    assert len(worker["mailer"].sent) == 1


async def test_sla_task_and_disabled_poller(api, worker, owner):
    tid = await new_ticket(api, email=unique_email())
    owner.execute("UPDATE support.tickets SET sla_started_at = now() - interval '2 hours', "
                  "sla_due_at = now() - interval '1 minute' WHERE id = %s", [tid])
    result = await tasks.sla_check.func(ticket_id=tid)
    assert result["stages"] == [50, 80, 100]
    assert await tasks.poll_inbox.func(timestamp=0) == {"inbound_email": "off"}
