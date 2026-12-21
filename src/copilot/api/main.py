"""The Copilot API: intake for every channel, staff sign-in, tickets and their audit trail,
the approval inbox, and the manager console (live queue, events, metrics).

Intake is public (customers use it). Everything else needs a staff token from
POST /v1/auth/token, sent as `Authorization: Bearer <token>`; approval decisions also need the
approval's role. The inbox page at /inbox uses the same API.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from copilot import __version__, approvals, audit, outbound, timers, tracing
from copilot.adapters import build_adapters
from copilot.api import console
from copilot.auth import AuthError, SignInThrottle, Staff, TokenSigner, authenticate, load_staff
from copilot.config import Settings, get_settings
from copilot.db import open_pool
from copilot.domain import InboundMessage, Ticket, TicketStatus
from copilot.graph.grounding import strip_citations
from copilot.intake.service import IntakeRejected, IntakeResult, IntakeService
from copilot.intake.sla import SlaPolicy
from copilot.masking import install_log_masking

log = logging.getLogger(__name__)
_STATIC = Path(__file__).parent / "static"
_bearer = HTTPBearer(auto_error=False)


async def current_staff(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Staff:
    """The signed-in staff member, with roles re-read from the database on every request."""
    if credentials is None:
        raise HTTPException(401, "sign in first", headers={"WWW-Authenticate": "Bearer"})
    try:
        staff_id = request.app.state.signer.verify(credentials.credentials)
    except AuthError as exc:
        raise HTTPException(401, str(exc), headers={"WWW-Authenticate": "Bearer"}) from exc
    async with request.app.state.pool.connection() as conn:
        staff = await load_staff(conn, staff_id)
    if staff is None:
        raise HTTPException(401, "this account is not active", headers={"WWW-Authenticate": "Bearer"})
    return staff


CurrentStaff = Annotated[Staff, Depends(current_staff)]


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
        app.state.signer = TokenSigner(settings.jwt_secret, settings.jwt_ttl_minutes)
        app.state.throttle = SignInThrottle(settings.sign_in_max_failures, settings.sign_in_window_seconds)
        app.state.settings = settings
        app.state.broadcaster = console.Broadcaster(settings.database_url)
        install_log_masking()
        app.state.tracer = tracing.install(tracing.from_settings(settings))
        try:
            yield
        finally:
            await app.state.broadcaster.aclose()
            await app.state.tracer.aclose()
            await adapters.aclose()
            await pool.close()

    app = FastAPI(title="Support Ops Copilot", version=__version__, lifespan=lifespan)
    if settings.console_origins:
        app.add_middleware(CORSMiddleware, allow_origins=settings.console_origins,
                           allow_methods=["GET", "POST"], allow_headers=["Authorization", "Content-Type"])
    app.include_router(_intake_router(), prefix="/v1/intake", tags=["intake"])
    app.include_router(_auth_router(), prefix="/v1/auth", tags=["auth"])
    app.include_router(_tickets_router(), prefix="/v1/tickets", tags=["tickets"],
                       dependencies=[Depends(current_staff)])
    app.include_router(_approvals_router(), prefix="/v1/approvals", tags=["approvals"])
    app.include_router(console.router(current_staff), prefix="/v1")

    @app.get("/inbox", include_in_schema=False)
    async def inbox_page() -> FileResponse:
        return FileResponse(_STATIC / "inbox.html", media_type="text/html")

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
    # Chat only: the key the widget reads this session's replies with.
    chat_token: str | None = None


class ChatMessageOut(BaseModel):
    id: int
    direction: str
    author: str
    body: str
    created_at: datetime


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
    async def chat(body: ChatIn, service: Service, request: Request) -> IntakeOut:
        result = await _receive(service, _to_message(
            channel="chat", sender_email=body.email, sender_name=body.name,
            body=body.message, chat_session_id=body.session_id))
        return IntakeOut(**asdict(result), chat_token=request.app.state.signer.chat_token(body.session_id))

    @router.get("/chat/{session_id}/messages", response_model=list[ChatMessageOut])
    async def chat_messages(
        session_id: str, request: Request,
        x_chat_token: Annotated[str | None, Header()] = None,
        after: Annotated[int, Query(ge=0)] = 0,
    ) -> list[dict]:
        """The chat widget's view of its session: the customer's messages and the replies
        delivered to it. Needs the token intake issued for this session."""
        if not request.app.state.signer.verify_chat(session_id, x_chat_token or ""):
            raise HTTPException(403, "wrong or missing chat token")
        async with request.app.state.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT m.id, m.direction, CASE WHEN m.direction = 'outbound' THEN 'support' "
                "ELSE m.author END AS author, m.body, m.created_at FROM support.messages m "
                "JOIN support.tickets t ON t.id = m.ticket_id WHERE t.chat_session_id = %s AND m.id > %s "
                "AND (m.direction = 'inbound' OR (m.direction = 'outbound' AND m.delivery_status = 'sent')) "
                "ORDER BY m.id", [session_id, after])
            return await cur.fetchall()

    return router


# Tickets -------------------------------------------------------------------------------------

class MessageOut(BaseModel):
    id: int
    direction: str
    channel: str
    author: str
    body: str
    external_id: str | None
    delivery_status: str | None = None
    delivery_error: str | None = None
    delivered_at: datetime | None = None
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


class BriefOut(BaseModel):
    id: int
    queue: str
    brief: dict
    model: str | None
    created_at: datetime


class ApprovalSummary(BaseModel):
    id: int
    proposal_id: int
    action_type: str
    params: dict
    required_role: str
    status: str
    requested_by: str
    decided_by: str | None
    decided_at: datetime | None
    comment: str | None
    edited_params: dict | None
    expires_at: datetime


class RunOut(BaseModel):
    id: int
    run_no: int
    graph_version: str
    status: str
    outcome: str | None
    error: str | None
    started_at: datetime
    finished_at: datetime | None
    trace_id: str | None
    trace_url: str | None = None   # the run in Langfuse, when tracing is on


class EvidenceOut(BaseModel):
    chunk_id: str
    rank: int
    rerank_score: float | None
    is_policy: bool
    title: str | None = None


class IssueDetail(BaseModel):
    id: int
    run_id: int | None
    position: int
    category: str
    product_area: str | None
    urgency: str | None
    summary: str | None
    status: str
    route: str | None
    confidence: float | None
    evidence: list[EvidenceOut] = []


class ProposalOut(BaseModel):
    id: int
    issue_id: int | None
    run_id: int | None
    action_type: str
    params: dict
    rationale: str | None
    evidence_ids: list[str]
    policy_outcome: str | None
    policy_reasons: list | None
    required_role: str | None
    action_status: str | None
    action_error: str | None
    created_at: datetime


class CostOut(BaseModel):
    model_calls: int
    input_tokens: int
    output_tokens: int
    compute_seconds: float
    gpu_cost_usd: float
    api_cost_usd: float


class TicketDetail(Ticket):
    messages: list[MessageOut]
    drafts: list[DraftOut] = []
    briefs: list[BriefOut] = []
    approvals: list[ApprovalSummary] = []
    runs: list[RunOut] = []
    issues: list[IssueDetail] = []
    proposals: list[ProposalOut] = []
    cost: CostOut | None = None


class ReplyIn(BaseModel):
    body: str = Field(min_length=1, max_length=20_000)
    # True: the reply settles the ticket. False: it asks the customer something.
    resolve: bool = False
    # The drafted reply this one was made from, if any: it is marked sent, other drafts discarded.
    draft_id: int | None = None


class ReplyOut(BaseModel):
    message_id: int
    status: str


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
            cur = await conn.execute(
                "SELECT * FROM support.case_briefs WHERE ticket_id = %s ORDER BY id DESC", [ticket["id"]])
            ticket["briefs"] = await cur.fetchall()
            cur = await conn.execute(
                "SELECT a.*, p.action_type, p.params FROM support.approvals a "
                "JOIN support.proposals p ON p.id = a.proposal_id WHERE a.ticket_id = %s ORDER BY a.id",
                [ticket["id"]])
            ticket["approvals"] = await cur.fetchall()
            cur = await conn.execute(
                "SELECT * FROM support.case_runs WHERE ticket_id = %s ORDER BY id", [ticket["id"]])
            tracer = tracing.tracer()
            ticket["runs"] = [{**r, "trace_url": tracer.trace_url(r["trace_id"])}
                              for r in await cur.fetchall()]
            cur = await conn.execute(
                "SELECT i.*, coalesce((SELECT jsonb_agg(jsonb_build_object("
                "  'chunk_id', e.chunk_id, 'rank', e.rank, 'rerank_score', e.rerank_score, "
                "  'is_policy', e.is_policy, 'title', c.title_path) ORDER BY e.rank) "
                "  FROM support.issue_evidence e LEFT JOIN kb.chunks c ON c.id = e.chunk_id "
                "  WHERE e.issue_id = i.id), '[]') AS evidence "
                "FROM support.issues i WHERE i.ticket_id = %s ORDER BY i.id", [ticket["id"]])
            ticket["issues"] = await cur.fetchall()
            cur = await conn.execute(
                "SELECT p.id, p.issue_id, p.run_id, p.action_type, p.params, p.rationale, "
                "p.evidence_ids, p.created_at, d.outcome AS policy_outcome, "
                "d.reasons AS policy_reasons, d.required_role, x.status AS action_status, "
                "x.error AS action_error FROM support.proposals p "
                "LEFT JOIN LATERAL (SELECT * FROM support.policy_decisions d WHERE d.proposal_id = p.id "
                "                   ORDER BY d.id DESC LIMIT 1) d ON true "
                "LEFT JOIN support.actions x ON x.proposal_id = p.id "
                "WHERE p.ticket_id = %s ORDER BY p.id", [ticket["id"]])
            ticket["proposals"] = await cur.fetchall()
            cur = await conn.execute(
                "SELECT model_calls, input_tokens, output_tokens, compute_ms / 1000.0 AS compute_seconds, "
                "gpu_cost_usd, api_cost_usd FROM metrics.ticket_facts WHERE ticket_id = %s",
                [ticket["id"]])
            ticket["cost"] = await cur.fetchone()
        return ticket

    @router.post("/{key}/reply", status_code=202, response_model=ReplyOut)
    async def reply(key: str, body: ReplyIn, request: Request, staff: CurrentStaff) -> dict:
        """A person answers the customer. The reply is queued for delivery in the same
        transaction; resolving also schedules the close-if-quiet follow-up."""
        settings = request.app.state.settings
        async with request.app.state.pool.connection() as conn, conn.transaction():
            ticket = await load_ticket(conn, key)
            cur = await conn.execute("SELECT status FROM support.tickets WHERE id = %s FOR UPDATE",
                                     [ticket["id"]])
            status = (await cur.fetchone())["status"]
            if status in ("closed", "processing"):
                raise HTTPException(409, f"the ticket is {status}")
            tid = ticket["id"]
            message_id = await outbound.queue_reply(conn, ticket_id=tid, body=body.body,
                                                    author=staff.email, settings=settings)
            if body.draft_id is not None:
                cur = await conn.execute("UPDATE support.drafts SET status = 'sent' WHERE id = %s AND "
                                         "ticket_id = %s AND status = 'draft' RETURNING id",
                                         [body.draft_id, tid])
                if await cur.fetchone() is None:
                    raise HTTPException(409, "that draft is not an open draft of this ticket")
            await conn.execute("UPDATE support.drafts SET status = 'discarded' WHERE ticket_id = %s "
                               "AND status = 'draft'", [tid])
            new_status = "resolved" if body.resolve else "awaiting_customer"
            await conn.execute(
                "UPDATE support.tickets SET status = %s, owner = coalesce(owner, %s), updated_at = now(), "
                "resolution_kind = CASE WHEN %s THEN 'human' ELSE resolution_kind END, "
                "resolved_at = CASE WHEN %s THEN now() ELSE resolved_at END WHERE id = %s",
                [new_status, staff.email, body.resolve, body.resolve, tid])
            await audit.record(conn, ticket_id=tid, actor_type="person", actor_id=staff.email,
                               event_type="replied", payload={"message_id": message_id,
                                                              "draft_id": body.draft_id,
                                                              "channel": ticket["channel"]})
            if body.resolve:
                # Nothing proposed for this ticket may run after a person settled it.
                await conn.execute(
                    "UPDATE support.approvals SET status = 'expired', decided_by = %s, decided_at = now(), "
                    "comment = 'withdrawn: resolved by a person' WHERE ticket_id = %s AND status = 'pending'",
                    [staff.email, tid])
                await audit.record(conn, ticket_id=tid, actor_type="person", actor_id=staff.email,
                                   event_type="resolved", payload={"resolution_kind": "human",
                                                                   "previous_status": status})
                await timers.schedule_after_reply(conn, ticket_id=tid, settings=settings)
        return {"message_id": message_id, "status": new_status}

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


# Auth ----------------------------------------------------------------------------------------

class TokenIn(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=500)


class StaffOut(BaseModel):
    id: int
    email: str
    name: str
    roles: list[str]


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    staff: StaffOut


def _client_address(request: Request) -> str | None:
    """The caller's address. Behind the console's Caddy, which replaces any X-Forwarded-For a
    client sends with the address it saw, that header is the real client; the API's own port is
    bound to localhost, so nothing else can reach it to forge one."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip() or None
    return request.client.host if request.client else None


def _auth_router() -> APIRouter:
    router = APIRouter()

    @router.post("/token", response_model=TokenOut)
    async def token(body: TokenIn, request: Request) -> dict:
        throttle: SignInThrottle = request.app.state.throttle
        client = _client_address(request)
        wait = throttle.retry_after(body.email, client)
        if wait:
            raise HTTPException(429, "too many failed sign-ins; try again later",
                                headers={"Retry-After": str(wait)})
        async with request.app.state.pool.connection() as conn:
            staff = await authenticate(conn, body.email, body.password)
        if staff is None:
            throttle.failed(body.email, client)
            raise HTTPException(401, "wrong email or password")
        throttle.succeeded(body.email)
        access, expires = request.app.state.signer.issue(staff)
        return {"access_token": access, "expires_at": expires, "staff": staff.model_dump()}

    @router.get("/me", response_model=StaffOut)
    async def me(staff: CurrentStaff) -> Staff:
        return staff

    return router


# Approvals -----------------------------------------------------------------------------------

class ApprovalCard(BaseModel):
    """One approval, with what an approver needs to decide it: the proposal, the evidence it
    cites, policy's reasons and the facts policy saw, and the drafted reply."""

    id: int
    status: str
    required_role: str
    requested_by: str
    decided_by: str | None
    decided_at: datetime | None
    comment: str | None
    edited_params: dict | None
    expires_at: datetime
    created_at: datetime
    escalated_from: int | None
    can_decide: bool
    ticket_id: int
    ticket_ref: str
    subject: str | None
    tier: str | None
    customer_id: str | None
    priority: str | None
    sla_due_at: datetime | None
    contact_email: str
    proposal_id: int
    action_type: str
    params: dict
    rationale: str | None
    evidence_ids: list[str]
    payload_hash: str
    policy_outcome: str | None
    policy_reasons: list[str] | None
    policy_input: dict | None
    policy_version: str | None
    draft: str | None
    evidence: list[dict]


def _approvals_router() -> APIRouter:
    router = APIRouter()

    @router.get("", response_model=list[ApprovalCard])
    async def inbox(
        request: Request, staff: CurrentStaff,
        status: Annotated[str, Query(pattern="^(pending|approved|rejected|edited|expired)$")] = "pending",
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> list[dict]:
        async with request.app.state.pool.connection() as conn:
            return await approvals.inbox(conn, staff, status=status, limit=limit)

    @router.get("/{approval_id}", response_model=ApprovalCard)
    async def get_approval(approval_id: int, request: Request, staff: CurrentStaff) -> dict:
        async with request.app.state.pool.connection() as conn:
            row = await approvals.card(conn, approval_id, staff)
        if row is None or row["required_role"] not in staff.roles:
            raise HTTPException(404, "approval not found")
        return row

    @router.post("/{approval_id}/decision", response_model=ApprovalCard)
    async def decide(approval_id: int, body: approvals.DecisionIn, request: Request,
                     staff: CurrentStaff) -> dict:
        settings = request.app.state.settings
        async with request.app.state.pool.connection() as conn:
            try:
                async with conn.transaction():
                    await approvals.decide(conn, approval_id, staff, body, queue=settings.worker_queue)
            except approvals.DecisionRefused as exc:
                raise HTTPException(exc.status, str(exc)) from exc
            return await approvals.card(conn, approval_id, staff)

    return router


app = create_app()
