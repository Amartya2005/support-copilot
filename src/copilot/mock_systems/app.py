"""HTTP API of the simulated company systems.

Each system has its own route prefix and its own schema, and the Copilot reaches them only
through adapters, as it would real CRM, billing, subscription and entitlement services.
Write endpoints require an Idempotency-Key header and replay the first response for a
repeated key, the way real payment APIs do.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

from copilot.config import Settings, get_settings
from copilot.db import open_pool
from copilot.mock_systems.faults import SYSTEMS, FaultConfig, FaultInjector


def create_app(settings: Settings | None = None, faults: FaultInjector | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.pool = await open_pool(settings.mock_database_url)
        try:
            yield
        finally:
            await app.state.pool.close()

    app = FastAPI(title="Simulated company systems", lifespan=lifespan)
    app.state.faults = faults or FaultInjector()

    app.include_router(_faults_router())
    app.include_router(_crm_router())
    app.include_router(_billing_router())
    app.include_router(_subs_router())
    app.include_router(_entitlements_router())

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    return app


# Shared plumbing -------------------------------------------------------------------------

def _pool(request: Request) -> AsyncConnectionPool:
    return request.app.state.pool


def _faults(request: Request) -> FaultInjector:
    return request.app.state.faults


def _system(name: str) -> Callable[[Request], Awaitable[None]]:
    async def apply_faults(request: Request) -> None:
        await _faults(request).apply(name)

    return apply_faults


IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=200)]


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


async def _idempotent(
    request: Request,
    system: str,
    key: str,
    body: dict[str, Any],
    write: Callable[[AsyncConnection], Awaitable[tuple[int, Any]]],
) -> JSONResponse:
    """Run `write` once per Idempotency-Key and replay its response for repeats.

    The key, the write, and the stored response commit in one transaction. Reusing a key
    with a different request is refused, as real payment APIs do.
    """
    endpoint = request.url.path
    request_hash = hashlib.sha256(
        json.dumps({"endpoint": endpoint, "body": body}, sort_keys=True, default=str).encode()
    ).hexdigest()
    table = f"{system}.idempotency_keys"
    async with _pool(request).connection() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                           [f"{system}:{key}"])
        cur = await conn.execute(
            f"SELECT request_hash, status_code, response FROM {table} WHERE key = %s", [key])
        stored = await cur.fetchone()
        if stored is not None:
            if stored["request_hash"] != request_hash:
                raise HTTPException(422, "Idempotency-Key was already used with a different request")
            return JSONResponse(stored["response"], status_code=stored["status_code"],
                                headers={"Idempotent-Replayed": "true"})
        status, response = await write(conn)
        response = jsonable_encoder(response)
        await conn.execute(
            f"INSERT INTO {table} (key, endpoint, request_hash, status_code, response) "
            "VALUES (%s, %s, %s, %s, %s)",
            [key, endpoint, request_hash, status, Jsonb(response)],
        )
    # Committed. An injected failure here hides a write that really happened.
    _faults(request).after_write(system)
    return JSONResponse(response, status_code=status)


async def _fetch_all(request: Request, query: str, params: list) -> list[dict]:
    async with _pool(request).connection() as conn:
        cur = await conn.execute(query, params)
        return await cur.fetchall()


async def _fetch_one(request: Request, query: str, params: list, not_found: str) -> dict:
    rows = await _fetch_all(request, query, params)
    if not rows:
        raise HTTPException(404, not_found)
    return rows[0]


# Faults ------------------------------------------------------------------------------------

def _faults_router() -> APIRouter:
    router = APIRouter(prefix="/_faults", tags=["faults"])

    @router.get("")
    async def list_faults(request: Request) -> dict:
        return {"systems": list(SYSTEMS), "faults": _faults(request).snapshot()}

    @router.put("/{system}")
    async def set_fault(system: str, config: FaultConfig, request: Request) -> dict:
        _faults(request).set(system, config)
        return _faults(request).snapshot()

    @router.delete("/{system}")
    async def clear_fault(system: str, request: Request) -> dict:
        _faults(request).clear(system)
        return _faults(request).snapshot()

    @router.delete("")
    async def clear_all(request: Request) -> dict:
        _faults(request).clear()
        return {}

    return router


# CRM ------------------------------------------------------------------------------------

def _crm_router() -> APIRouter:
    router = APIRouter(prefix="/crm", tags=["crm"], dependencies=[Depends(_system("crm"))])

    @router.get("/contacts/lookup")
    async def lookup_contact(email: str, request: Request) -> dict:
        row = await _fetch_one(
            request,
            """
            SELECT to_jsonb(ct) AS contact, to_jsonb(cu) AS customer
              FROM crm.contacts ct JOIN crm.customers cu ON cu.id = ct.customer_id
             WHERE lower(ct.email) = lower(%s)
            """,
            [email],
            "no contact with that email",
        )
        return row

    @router.get("/customers/{customer_id}")
    async def get_customer(customer_id: str, request: Request) -> dict:
        customer = await _fetch_one(request, "SELECT * FROM crm.customers WHERE id = %s",
                                    [customer_id], "customer not found")
        customer["contacts"] = await _fetch_all(
            request, "SELECT * FROM crm.contacts WHERE customer_id = %s ORDER BY id", [customer_id])
        return customer

    return router


# Billing ----------------------------------------------------------------------------------

class RefundRequest(BaseModel):
    charge_id: str
    amount_cents: int = Field(gt=0)
    reason: str = Field(min_length=1, max_length=200)


class CreditRequest(BaseModel):
    customer_id: str
    amount_cents: int = Field(gt=0)
    reason: str = Field(min_length=1, max_length=200)


def _billing_router() -> APIRouter:
    router = APIRouter(prefix="/billing", tags=["billing"],
                       dependencies=[Depends(_system("billing"))])

    @router.get("/customers/{customer_id}/invoices")
    async def list_invoices(customer_id: str, request: Request, limit: int = 12) -> list[dict]:
        return await _fetch_all(
            request,
            """
            SELECT i.*,
                   coalesce((SELECT jsonb_agg(to_jsonb(c) ORDER BY c.created_at)
                               FROM billing.charges c WHERE c.invoice_id = i.id), '[]') AS charges
              FROM billing.invoices i
             WHERE i.customer_id = %s
             ORDER BY i.issued_at DESC
             LIMIT %s
            """,
            [customer_id, min(limit, 100)],
        )

    @router.get("/customers/{customer_id}/refunds")
    async def list_refunds(customer_id: str, request: Request) -> list[dict]:
        return await _fetch_all(
            request,
            "SELECT * FROM billing.refunds WHERE customer_id = %s ORDER BY created_at DESC",
            [customer_id])

    @router.get("/customers/{customer_id}/chargebacks")
    async def list_chargebacks(customer_id: str, request: Request) -> list[dict]:
        return await _fetch_all(
            request,
            "SELECT * FROM billing.chargebacks WHERE customer_id = %s ORDER BY created_at DESC",
            [customer_id])

    @router.post("/refunds", status_code=201)
    async def create_refund(body: RefundRequest, key: IdempotencyKey,
                            request: Request) -> JSONResponse:
        async def write(conn: AsyncConnection) -> tuple[int, Any]:
            cur = await conn.execute(
                "SELECT * FROM billing.charges WHERE id = %s FOR UPDATE", [body.charge_id])
            charge = await cur.fetchone()
            if charge is None:
                raise HTTPException(404, "charge not found")
            if charge["status"] != "succeeded":
                raise HTTPException(422, "only succeeded charges can be refunded")
            cur = await conn.execute(
                "SELECT coalesce(sum(amount_cents), 0) AS total FROM billing.refunds "
                "WHERE charge_id = %s", [body.charge_id])
            already = (await cur.fetchone())["total"]
            if already + body.amount_cents > charge["amount_cents"]:
                raise HTTPException(
                    422, f"refund exceeds charge: {already} of {charge['amount_cents']} "
                         "cents already refunded")
            cur = await conn.execute(
                "INSERT INTO billing.refunds (id, charge_id, customer_id, amount_cents, reason) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING *",
                [_new_id("re"), charge["id"], charge["customer_id"], body.amount_cents, body.reason])
            return 201, await cur.fetchone()

        return await _idempotent(request, "billing", key, body.model_dump(), write)

    @router.post("/credits", status_code=201)
    async def create_credit(body: CreditRequest, key: IdempotencyKey,
                            request: Request) -> JSONResponse:
        async def write(conn: AsyncConnection) -> tuple[int, Any]:
            cur = await conn.execute(
                "INSERT INTO billing.credits (id, customer_id, amount_cents, reason) "
                "VALUES (%s, %s, %s, %s) RETURNING *",
                [_new_id("cr"), body.customer_id, body.amount_cents, body.reason])
            return 201, await cur.fetchone()

        return await _idempotent(request, "billing", key, body.model_dump(), write)

    return router


# Subscriptions -----------------------------------------------------------------------------

class ChangePlanRequest(BaseModel):
    plan_code: str
    seats: int | None = Field(default=None, gt=0)


def _subs_router() -> APIRouter:
    router = APIRouter(prefix="/subs", tags=["subs"], dependencies=[Depends(_system("subs"))])

    @router.get("/plans")
    async def list_plans(request: Request) -> list[dict]:
        return await _fetch_all(request, "SELECT * FROM subs.plans ORDER BY seat_price_cents", [])

    @router.get("/customers/{customer_id}/subscription")
    async def get_subscription(customer_id: str, request: Request) -> dict:
        return await _fetch_one(
            request,
            "SELECT s.*, to_jsonb(p) AS plan FROM subs.subscriptions s "
            "JOIN subs.plans p ON p.code = s.plan_code WHERE s.customer_id = %s",
            [customer_id], "no subscription for customer")

    @router.post("/customers/{customer_id}/change-plan")
    async def change_plan(customer_id: str, body: ChangePlanRequest, key: IdempotencyKey,
                          request: Request) -> JSONResponse:
        async def write(conn: AsyncConnection) -> tuple[int, Any]:
            cur = await conn.execute("SELECT 1 FROM subs.plans WHERE code = %s", [body.plan_code])
            if await cur.fetchone() is None:
                raise HTTPException(422, "unknown plan")
            cur = await conn.execute(
                "UPDATE subs.subscriptions SET plan_code = %s, seats = coalesce(%s, seats), "
                "updated_at = now() WHERE customer_id = %s RETURNING *",
                [body.plan_code, body.seats, customer_id])
            row = await cur.fetchone()
            if row is None:
                raise HTTPException(404, "no subscription for customer")
            return 200, row

        return await _idempotent(request, "subs", key,
                                 {"customer_id": customer_id, **body.model_dump()}, write)

    return router


# Entitlements ------------------------------------------------------------------------------

def _entitlements_router() -> APIRouter:
    router = APIRouter(prefix="/entitlements", tags=["entitlements"],
                       dependencies=[Depends(_system("entitlements"))])

    @router.get("/customers/{customer_id}/workspaces")
    async def list_workspaces(customer_id: str, request: Request) -> list[dict]:
        return await _fetch_all(
            request,
            "SELECT * FROM entitlements.workspaces WHERE customer_id = %s ORDER BY id",
            [customer_id])

    @router.get("/customers/{customer_id}/users")
    async def list_users(customer_id: str, request: Request) -> list[dict]:
        return await _fetch_all(
            request,
            "SELECT u.* FROM entitlements.users u JOIN entitlements.workspaces w "
            "ON w.id = u.workspace_id WHERE w.customer_id = %s ORDER BY u.email",
            [customer_id])

    @router.post("/workspaces/{workspace_id}/restore")
    async def restore_workspace(workspace_id: str, key: IdempotencyKey,
                                request: Request) -> JSONResponse:
        async def write(conn: AsyncConnection) -> tuple[int, Any]:
            cur = await conn.execute(
                "UPDATE entitlements.workspaces SET status = 'active', suspended_reason = NULL, "
                "updated_at = now() WHERE id = %s RETURNING *", [workspace_id])
            row = await cur.fetchone()
            if row is None:
                raise HTTPException(404, "workspace not found")
            return 200, row

        return await _idempotent(request, "entitlements", key,
                                 {"workspace_id": workspace_id}, write)

    @router.post("/users/{email}/reset-mfa")
    async def reset_mfa(email: str, key: IdempotencyKey, request: Request) -> JSONResponse:
        async def write(conn: AsyncConnection) -> tuple[int, Any]:
            cur = await conn.execute(
                "UPDATE entitlements.users SET mfa_reset_at = now(), status = 'active' "
                "WHERE lower(email) = lower(%s) RETURNING *", [email])
            row = await cur.fetchone()
            if row is None:
                raise HTTPException(404, "user not found")
            return 200, row

        return await _idempotent(request, "entitlements", key, {"email": email.lower()}, write)

    return router


app = create_app()
