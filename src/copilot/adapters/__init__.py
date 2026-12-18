"""Adapters to the company systems. The Copilot reaches CRM, billing, subscriptions and
entitlements only through these, so a simulated system can be swapped for a real API
without touching the agents."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from copilot.adapters.base import AdapterError, AdapterUnavailable, CircuitBreaker
from copilot.adapters.crm import CrmAdapter
from copilot.config import Settings

__all__ = ["AdapterError", "AdapterUnavailable", "Adapters", "CrmAdapter", "build_adapters"]


@dataclass
class Adapters:
    client: httpx.AsyncClient
    crm: CrmAdapter

    async def aclose(self) -> None:
        await self.client.aclose()


def build_adapters(settings: Settings, transport: httpx.AsyncBaseTransport | None = None,
                   backoff_multiplier: float = 0.2) -> Adapters:
    client = httpx.AsyncClient(base_url=settings.mock_systems_url, transport=transport)

    def breaker() -> CircuitBreaker:
        return CircuitBreaker(settings.circuit_failure_threshold, settings.circuit_reset_seconds)

    common = {"timeout": settings.adapter_timeout_seconds,
              "max_attempts": settings.adapter_max_attempts,
              "backoff_multiplier": backoff_multiplier}
    return Adapters(client=client, crm=CrmAdapter(client, breaker=breaker(), **common))
