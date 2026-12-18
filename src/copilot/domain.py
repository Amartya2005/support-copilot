"""Shared types."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

Channel = Literal["email", "web_form", "chat"]
Tier = Literal["free", "starter", "business", "enterprise", "unknown"]
TierSource = Literal["crm", "not_found", "crm_unavailable"]
Priority = Literal["low", "normal", "high", "urgent"]
TicketStatus = Literal["received", "processing", "draft_ready", "awaiting_approval",
                       "awaiting_customer", "escalated", "resolved", "closed"]

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalise_email(value: str) -> str:
    value = value.strip().lower()
    if not _EMAIL.match(value):
        raise ValueError("not a valid email address")
    return value


class InboundMessage(BaseModel):
    """One message from any channel, before it is attached to a ticket."""

    channel: Channel
    sender_email: str
    sender_name: str | None = None
    subject: str | None = Field(default=None, max_length=500)
    body: str = Field(min_length=1, max_length=50_000)
    # Email only: Message-ID, and the IDs it replies to, used for threading and dedup.
    external_id: str | None = Field(default=None, max_length=500)
    in_reply_to: str | None = Field(default=None, max_length=500)
    references: list[str] = Field(default_factory=list, max_length=100)
    # Chat only: one chat session is one ticket.
    chat_session_id: str | None = Field(default=None, max_length=200)

    @field_validator("sender_email")
    @classmethod
    def _check_email(cls, value: str) -> str:
        return normalise_email(value)


class Ticket(BaseModel):
    """The canonical ticket every channel is turned into."""

    id: int
    ref: str
    channel: Channel
    status: TicketStatus
    subject: str | None
    contact_email: str
    contact_name: str | None
    customer_id: str | None
    tier: Tier
    tier_source: TierSource
    priority: Priority
    language: str | None
    language_confidence: float | None
    queue: str | None = None
    escalation_reason: str | None = None
    sla_due_at: datetime
    created_at: datetime
    updated_at: datetime
