"""CRM adapter: the only source of truth for who a customer is and which tier they are on."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from copilot.adapters.base import HttpAdapter


class CrmContact(BaseModel):
    id: str
    customer_id: str
    email: str
    name: str
    role: str


class CrmCustomer(BaseModel):
    id: str
    name: str
    tier: str
    account_status: str
    country: str | None = None
    preferred_language: str | None = None
    created_at: datetime
    # Present when the customer is fetched by id (who may ask for what: owner, billing ...).
    contacts: list[CrmContact] = []


class ContactLookup(BaseModel):
    contact: CrmContact
    customer: CrmCustomer


class CrmAdapter(HttpAdapter):
    system = "crm"

    async def lookup_contact(self, email: str) -> ContactLookup | None:
        response = await self._request("GET", "/crm/contacts/lookup", params={"email": email})
        return None if response is None else ContactLookup.model_validate(response.json())

    async def get_customer(self, customer_id: str) -> CrmCustomer | None:
        response = await self._request("GET", f"/crm/customers/{customer_id}")
        return None if response is None else CrmCustomer.model_validate(response.json())
