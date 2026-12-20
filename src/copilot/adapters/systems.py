"""Adapters for billing, subscriptions and entitlements.

Every write takes an idempotency key, sent as the `Idempotency-Key` header: the system
remembers the key and replays the first response, so a retried call (after a timeout that
hid a success, or a worker crash) can never refund or change anything twice. Only the
executor (copilot.actions.executor) calls the write methods.
"""

from __future__ import annotations

from typing import Any

from copilot.adapters.base import AdapterError, HttpAdapter


def _key(idempotency_key: str) -> dict[str, str]:
    return {"Idempotency-Key": idempotency_key}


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

    async def create_refund(self, *, charge_id: str, amount_cents: int, reason: str,
                            idempotency_key: str) -> dict[str, Any]:
        r = await self._request("POST", "/billing/refunds", headers=_key(idempotency_key), json={
            "charge_id": charge_id, "amount_cents": amount_cents, "reason": reason})
        if r is None:
            raise AdapterError(self.system, 404, "charge not found")
        return r.json()

    async def create_credit(self, *, customer_id: str, amount_cents: int, reason: str,
                            idempotency_key: str) -> dict[str, Any]:
        r = await self._request("POST", "/billing/credits", headers=_key(idempotency_key), json={
            "customer_id": customer_id, "amount_cents": amount_cents, "reason": reason})
        return r.json()


class SubscriptionsAdapter(HttpAdapter):
    system = "subs"

    async def subscription(self, customer_id: str) -> dict[str, Any] | None:
        r = await self._request("GET", f"/subs/customers/{customer_id}/subscription")
        return None if r is None else r.json()

    async def plans(self) -> list[dict[str, Any]]:
        r = await self._request("GET", "/subs/plans")
        return [] if r is None else r.json()

    async def change_plan(self, *, customer_id: str, plan_code: str, seats: int | None,
                          idempotency_key: str) -> dict[str, Any]:
        r = await self._request("POST", f"/subs/customers/{customer_id}/change-plan",
                                headers=_key(idempotency_key),
                                json={"plan_code": plan_code, "seats": seats})
        if r is None:
            raise AdapterError(self.system, 404, "no subscription for customer")
        return r.json()


class EntitlementsAdapter(HttpAdapter):
    system = "entitlements"

    async def workspaces(self, customer_id: str) -> list[dict[str, Any]]:
        r = await self._request("GET", f"/entitlements/customers/{customer_id}/workspaces")
        return [] if r is None else r.json()

    async def users(self, customer_id: str) -> list[dict[str, Any]]:
        r = await self._request("GET", f"/entitlements/customers/{customer_id}/users")
        return [] if r is None else r.json()

    async def restore_workspace(self, *, workspace_id: str, idempotency_key: str) -> dict[str, Any]:
        r = await self._request("POST", f"/entitlements/workspaces/{workspace_id}/restore",
                                headers=_key(idempotency_key))
        if r is None:
            raise AdapterError(self.system, 404, "workspace not found")
        return r.json()

    async def reset_mfa(self, *, email: str, idempotency_key: str) -> dict[str, Any]:
        r = await self._request("POST", f"/entitlements/users/{email}/reset-mfa",
                                headers=_key(idempotency_key))
        if r is None:
            raise AdapterError(self.system, 404, "user not found")
        return r.json()
