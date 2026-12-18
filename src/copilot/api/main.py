"""The Copilot API: intake for every channel, and read access to tickets and their audit trail.

Milestone 1 has no authentication: bind it to localhost only. JWT auth with roles arrives with
the approval inbox (milestone 4).
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from copilot import audit
from copilot.adapters import build_adapters
from copilot.config import Settings, get_settings
from copilot.db import open_pool
from copilot.domain import InboundMessage, Ticket, TicketStatus
from copilot.graph.grounding import strip_citations
from copilot.intake.service import IntakeRejected, IntakeResult, IntakeService
from copilot.intake.sla import SlaPolicy

log = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    systems_transport: httpx.AsyncBaseTransport | None = None,
    adapter_backoff: float = 0.2,
) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        pool = await open_pool(settings.database_url)
        adapters = build_adapters(settings, systems_transport, adapter_backoff)
        app.state.pool = pool
        app.state.adapters = adapters
        app.state.intake = IntakeService(pool, adapters.crm,
                                         SlaPolicy.from_file(settings.sla_config_path), settings)
        try:
            yield
        finally:
            await adapters.aclose()
            await pool.close()

    app = FastAPI(title="Support Ops Copilot", version="0.1.0", lifespan=lifespan)
    app.include_router(_intake_router(), prefix="/v1/intake", tags=["intake"])
    app.include_router(_tickets_router(), prefix="/v1/tickets", tags=["tickets"])

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict:
        return {"ok": True}

    @app.get("/readyz", tags=["ops"])
    async def readyz(request: Request) -> dict:
        async with request.app.state.pool.connection() as conn:
            await conn.execute("SELECT 1")
        return {"ok": True}

    return app


# Intake --------------------------------------------------------------------------------------

class WebFormIn(BaseModel):
    email: str
    name: str | None = Field(default=None, max_length=200)
    subject: str = Field(min_length=1, max_length=300)
    message: str = Field(min_length=1, max_length=20_000)


class EmailIn(BaseModel):
    """A parsed inbound email, as posted by the IMAP poller or the Mailpit bridge."""

    message_id: str = Field(min_length=3, max_length=500)
    from_email: str
    from_name: str | None = Field(default=None, max_length=200)
    subject: str | None = Field(default=None, max_length=500)
    text: str = Field(min_length=1, max_length=50_000)
    in_reply_to: str | None = None
    references: list[str] = Field(default_factory=list)


class ChatIn(BaseModel):
    session_id: str = Field(min_length=8, max_length=200)
    email: str
    name: str | None = Field(default=None, max_length=200)
    message: str = Field(min_length=1, max_length=10_000)


class IntakeOut(BaseModel):
    ticket_id: int
    ref: str
    status: str
    sla_due_at: datetime
    created: bool
    deduplicated: bool
    reopened: bool


def _intake(request: Request) -> IntakeService:
    return request.app.state.intake


async def _receive(service: IntakeService, msg: InboundMessage) -> IntakeResult:
    try:
        return await service.receive(msg)
    except IntakeRejected as exc:
        raise HTTPException(409, str(exc)) from exc


def _to_message(**kwargs) -> InboundMessage:
    try:
        return InboundMessage(**kwargs)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


Service = Annotated[IntakeService, Depends(_intake)]


def _intake_router() -> APIRouter:
    router = APIRouter()

    @router.post("/web-form", status_code=202, response_model=IntakeOut)
    async def web_form(body: WebFormIn, service: Service) -> IntakeResult:
        return await _receive(service, _to_message(
            channel="web_form", sender_email=body.email, sender_name=body.name,
            subject=body.subject, body=body.message))

    @router.post("/email", status_code=202, response_model=IntakeOut)
    async def email(body: EmailIn, service: Service) -> IntakeResult:
        return await _receive(service, _to_message(
            channel="email", sender_email=body.from_email, sender_name=body.from_name,
            subject=body.subject, body=body.text, external_id=body.message_id,
            in_reply_to=body.in_reply_to, references=body.references))

    @router.post("/chat", status_code=202, response_model=IntakeOut)
    async def chat(body: ChatIn, service: Service) -> IntakeResult:
        return await _receive(service, _to_message(
            channel="chat", sender_email=body.email, sender_name=body.name,
            body=body.message, chat_session_id=body.session_id))

    return router


# Tickets -------------------------------------------------------------------------------------

class MessageOut(BaseModel):
    id: int
    direction: str
    channel: str
    author: str
    body: str
    external_id: str | None
    created_at: datetime


class DraftOut(BaseModel):
    """A reply drafted for a person to review. `reply` is the customer-facing text with the
    citation markers removed; `body` keeps them for the reviewer."""

    id: int
    issue_id: int | None
    body: str
    reply: str
    internal_note: str | None
    citations: list[str]
    grounding: dict
    model: str
    prompt_version: str
    status: str
    created_at: datetime


class TicketDetail(Ticket):
    messages: list[MessageOut]
    drafts: list[DraftOut] = []


class AuditEventOut(BaseModel):
    seq: int
    created_at: datetime
    actor_type: str
    actor_id: str
    event_type: str
    payload: dict
    trace_id: str | None
    prev_hash: str | None
    hash: str


class AuditTrail(BaseModel):
    ticket_ref: str
    chain_intact: bool
    problems: list[dict]
    events: list[AuditEventOut]


def _ticket_key(key: str) -> tuple[str, object]:
    """Accept either the numeric id or the T-000123 reference."""
    if key.isdigit():
        return "id", int(key)
    return "ref", key.upper()


def _tickets_router() -> APIRouter:
    router = APIRouter()

    async def load_ticket(conn, key: str) -> dict:
        column, value = _ticket_key(key)
        cur = await conn.execute(f"SELECT * FROM support.tickets WHERE {column} = %s", [value])
        ticket = await cur.fetchone()
        if ticket is None:
            raise HTTPException(404, "ticket not found")
        return ticket

    @router.get("", response_model=list[Ticket])
    async def list_tickets(
        request: Request,
        status: TicketStatus | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> list[dict]:
        async with request.app.state.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM support.tickets WHERE (%(status)s::text IS NULL OR status = %(status)s) "
                "ORDER BY created_at DESC LIMIT %(limit)s",
                {"status": status, "limit": limit})
            return await cur.fetchall()

    @router.get("/{key}", response_model=TicketDetail)
    async def get_ticket(key: str, request: Request) -> dict:
        async with request.app.state.pool.connection() as conn:
            ticket = await load_ticket(conn, key)
            cur = await conn.execute(
                "SELECT * FROM support.messages WHERE ticket_id = %s ORDER BY created_at, id",
                [ticket["id"]])
            ticket["messages"] = await cur.fetchall()
            cur = await conn.execute(
                "SELECT * FROM support.drafts WHERE ticket_id = %s ORDER BY created_at DESC",
                [ticket["id"]])
            ticket["drafts"] = [{**d, "reply": strip_citations(d["body"])} for d in await cur.fetchall()]
        return ticket

    @router.get("/{key}/audit", response_model=AuditTrail)
    async def get_audit(key: str, request: Request) -> dict:
        async with request.app.state.pool.connection() as conn:
            ticket = await load_ticket(conn, key)
            cur = await conn.execute(
                "SELECT * FROM audit.events WHERE ticket_id = %s ORDER BY seq", [ticket["id"]])
            events = await cur.fetchall()
            problems = await audit.verify_chain(conn, f"ticket:{ticket['id']}")
        return {"ticket_ref": ticket["ref"], "chain_intact": not problems,
                "problems": problems, "events": events}

    return router


app = create_app()
