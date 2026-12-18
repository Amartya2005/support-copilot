"""Adapters to the company systems. The Copilot reaches CRM, billing, subscriptions and
entitlements only through these, so a simulated system can be swapped for a real API
without touching the agents."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from copilot.adapters.base import AdapterError, AdapterUnavailable, CircuitBreaker
from copilot.adapters.crm import CrmAdapter
from copilot.adapters.systems import BillingAdapter, EntitlementsAdapter, SubscriptionsAdapter
from copilot.config import Settings

__all__ = ["AdapterError", "AdapterUnavailable", "Adapters", "BillingAdapter", "CrmAdapter",
           "EntitlementsAdapter", "SubscriptionsAdapter", "build_adapters"]


@dataclass
class Adapters:
    client: httpx.AsyncClient
    crm: CrmAdapter
    billing: BillingAdapter
    subs: SubscriptionsAdapter
    entitlements: EntitlementsAdapter

    async def aclose(self) -> None:
        await self.client.aclose()


def build_adapters(settings: Settings, transport: httpx.AsyncBaseTransport | None = None,
                   backoff_multiplier: float = 0.2) -> Adapters:
    client = httpx.AsyncClient(base_url=settings.mock_systems_url, transport=transport)

    def make(cls):
        # One circuit breaker per system: a broken billing API must not stop CRM lookups.
        breaker = CircuitBreaker(settings.circuit_failure_threshold, settings.circuit_reset_seconds)
        return cls(client, breaker=breaker, timeout=settings.adapter_timeout_seconds,
                   max_attempts=settings.adapter_max_attempts, backoff_multiplier=backoff_multiplier)

    return Adapters(client=client, crm=make(CrmAdapter), billing=make(BillingAdapter),
                    subs=make(SubscriptionsAdapter), entitlements=make(EntitlementsAdapter))
