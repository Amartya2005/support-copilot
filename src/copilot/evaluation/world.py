"""Customers built for one test or one evaluation case each, straight into the simulated
systems.

Cases that execute actions change billing and entitlements, so each builds its own customer
instead of sharing the seeded demo accounts: a refund in one case can never change what the
policy sees in another.
"""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import psycopg

_numbers = itertools.count(1)

_PLANS = {"free": (0, 1), "starter": (1200, 1), "business": (2500, 5), "enterprise": (6000, 25)}


@dataclass
class Scenario:
    customer_id: str
    email: str
    workspace_id: str
    invoice_id: str | None = None
    charge_ids: list[str] = field(default_factory=list)
    amount_cents: int = 0
    users: list[str] = field(default_factory=list)

    @property
    def extra_charge_id(self) -> str:
        return self.charge_ids[-1]


def build_customer(owner: psycopg.Connection, *, tier: str = "business", role: str = "owner",
                   account_status: str = "active", age_days: int = 400, seats: int | None = None,
                   duplicate: bool = True, amount_cents: int | None = None,
                   suspended_reason: str | None = None, unpaid_invoice: bool = False,
                   refund_days_ago: int | None = None, chargeback: bool = False,
                   locked_user: bool = False) -> Scenario:
    n = next(_numbers)
    tag = uuid.uuid4().hex[:8]
    cid, wid = f"C-T{n:04d}", f"W-{90000 + n:05d}"
    email = f"owner.{tag}@scenario.example"
    now = datetime.now(UTC)
    seat_price, min_seats = _PLANS[tier]
    seats = seats or min_seats * 2
    amount = amount_cents if amount_cents is not None else seat_price * seats

    owner.execute("INSERT INTO crm.customers VALUES (%s, %s, %s, %s, 'US', 'en', %s)",
                  [cid, f"Scenario {tag}", tier, account_status, now - timedelta(days=age_days)])
    owner.execute("INSERT INTO crm.contacts VALUES (%s, %s, %s, %s, %s)",
                  [f"CT-T{n:05d}", cid, email, f"Owner {tag}", role])
    start = now.date().replace(day=1)
    owner.execute("INSERT INTO subs.subscriptions (id, customer_id, plan_code, status, seats, "
                  "current_period_start, current_period_end) VALUES (%s, %s, %s, 'active', %s, %s, %s)",
                  [f"sub_t{n}", cid, tier, seats, start, start + timedelta(days=30)])
    owner.execute("INSERT INTO entitlements.workspaces (id, customer_id, name, status, suspended_reason, "
                  "seats) VALUES (%s, %s, %s, %s, %s, %s)",
                  [wid, cid, f"Scenario {tag}", "suspended" if suspended_reason else "active",
                   suspended_reason, seats])
    owner.execute("INSERT INTO entitlements.users VALUES (%s, %s, true, NULL, %s)",
                  [email, wid, "locked" if locked_user else "active"])
    scenario = Scenario(customer_id=cid, email=email, workspace_id=wid, amount_cents=amount,
                        users=[email])
    if locked_user:
        member = f"member.{tag}@scenario.example"
        owner.execute("INSERT INTO entitlements.users VALUES (%s, %s, true, NULL, 'locked')",
                      [member, wid])
        scenario.users.append(member)

    if amount:
        iid = f"INV-{900000 + n:06d}"
        issued = now - timedelta(hours=3)
        owner.execute("INSERT INTO billing.invoices VALUES (%s, %s, %s, %s, %s, 'USD', 'paid', %s)",
                      [iid, cid, start, start + timedelta(days=30), amount, issued])
        charges = [f"ch-{900000 + 2 * n:06d}"] + ([f"ch-{900001 + 2 * n:06d}"] if duplicate else [])
        for i, ch in enumerate(charges):
            owner.execute("INSERT INTO billing.charges VALUES (%s, %s, %s, %s, 'USD', 'succeeded', "
                          "NULL, %s)", [ch, iid, cid, amount, issued + timedelta(minutes=i + 1)])
        scenario.invoice_id, scenario.charge_ids = iid, charges
        if refund_days_ago is not None:
            owner.execute("INSERT INTO billing.refunds VALUES (%s, %s, %s, 100, 'goodwill', %s)",
                          [f"re-t{n}", charges[0], cid, now - timedelta(days=refund_days_ago)])
        if chargeback:
            owner.execute("INSERT INTO billing.chargebacks VALUES (%s, %s, %s, 'open', %s)",
                          [f"cb-t{n}", charges[0], cid, now - timedelta(days=1)])
        if unpaid_invoice:
            owner.execute("INSERT INTO billing.invoices VALUES (%s, %s, %s, %s, %s, 'USD', 'failed', %s)",
                          [f"INV-{950000 + n:06d}", cid, start, start + timedelta(days=30), amount,
                           now - timedelta(hours=1)])
    return scenario
