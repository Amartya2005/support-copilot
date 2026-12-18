"""Adapters: retries with backoff, explicit failure, circuit breaker."""

from __future__ import annotations

import httpx
import pytest

from copilot.adapters import AdapterError, AdapterUnavailable, CrmAdapter
from copilot.adapters.base import CircuitBreaker

CONTACT = {
    "contact": {"id": "CT-1", "customer_id": "C-1", "email": "a@b.example", "name": "A",
                "role": "owner"},
    "customer": {"id": "C-1", "name": "Acme", "tier": "business", "account_status": "active",
                 "created_at": "2025-01-01T00:00:00Z"},
}


def _adapter(responses: list, breaker: CircuitBreaker | None = None, attempts: int = 3):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        item = responses[min(len(calls) - 1, len(responses) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://crm")
    adapter = CrmAdapter(client, timeout=1, max_attempts=attempts, backoff_multiplier=0,
                         breaker=breaker or CircuitBreaker(100, 30))
    return adapter, calls


async def test_retries_transient_failures_then_succeeds():
    adapter, calls = _adapter([httpx.Response(503), httpx.ConnectTimeout("slow"),
                               httpx.Response(200, json=CONTACT)])
    result = await adapter.lookup_contact("a@b.example")
    assert result.customer.tier == "business"
    assert len(calls) == 3


async def test_gives_up_with_an_explicit_reason():
    adapter, calls = _adapter([httpx.Response(500)])
    with pytest.raises(AdapterUnavailable, match="HTTP 500") as exc:
        await adapter.lookup_contact("a@b.example")
    assert exc.value.system == "crm"
    assert len(calls) == 3


async def test_not_found_is_none_and_not_retried():
    adapter, calls = _adapter([httpx.Response(404, json={"detail": "nope"})])
    assert await adapter.lookup_contact("x@y.example") is None
    assert len(calls) == 1


async def test_client_errors_are_not_retried():
    adapter, calls = _adapter([httpx.Response(422, json={"detail": "bad"})])
    with pytest.raises(AdapterError) as exc:
        await adapter.lookup_contact("x@y.example")
    assert exc.value.status == 422 and len(calls) == 1


async def test_circuit_opens_and_stops_calling_a_broken_system():
    now = [0.0]
    breaker = CircuitBreaker(threshold=2, reset_seconds=30, clock=lambda: now[0])
    adapter, calls = _adapter([httpx.Response(503)], breaker=breaker, attempts=1)
    for _ in range(2):
        with pytest.raises(AdapterUnavailable):
            await adapter.lookup_contact("a@b.example")
    assert breaker.is_open
    with pytest.raises(AdapterUnavailable, match="circuit open"):
        await adapter.lookup_contact("a@b.example")
    assert len(calls) == 2, "no call is made while the circuit is open"

    now[0] = 31.0  # half-open: one trial call goes through
    assert not breaker.is_open
    with pytest.raises(AdapterUnavailable, match="HTTP 503"):
        await adapter.lookup_contact("a@b.example")
    assert len(calls) == 3
