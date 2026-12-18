"""Read adapters for billing, subscriptions and entitlements. Write calls arrive with the
executor in milestone 3."""

from __future__ import annotations

from typing import Any

from copilot.adapters.base import HttpAdapter


class BillingAdapter(HttpAdapter):
    system = "billing"

    async def invoices(self, customer_id: str, limit: int = 6) -> list[dict[str, Any]]:
        r = await self._request("GET", f"/billing/customers/{customer_id}/invoices",
                                params={"limit": limit})
        return [] if r is None else r.json()

    async def refunds(self, customer_id: str) -> list[dict[str, Any]]:
        r = await self._request("GET", f"/billing/customers/{customer_id}/refunds")
        return [] if r is None else r.json()

    async def chargebacks(self, customer_id: str) -> list[dict[str, Any]]:
        r = await self._request("GET", f"/billing/customers/{customer_id}/chargebacks")
        return [] if r is None else r.json()


class SubscriptionsAdapter(HttpAdapter):
    system = "subs"

    async def subscription(self, customer_id: str) -> dict[str, Any] | None:
        r = await self._request("GET", f"/subs/customers/{customer_id}/subscription")
        return None if r is None else r.json()


class EntitlementsAdapter(HttpAdapter):
    system = "entitlements"

    async def workspaces(self, customer_id: str) -> list[dict[str, Any]]:
        r = await self._request("GET", f"/entitlements/customers/{customer_id}/workspaces")
        return [] if r is None else r.json()
