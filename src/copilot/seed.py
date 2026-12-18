"""Seeds the simulated company systems with a fictional SaaS customer base.

Deterministic for a given random seed, and dated relative to "now", so the demo scenarios
are always current. Besides a few hundred ordinary customers it plants the anomalies the
Copilot has to handle, and a set of named scenario customers used by the demo and the
evaluation set:

  scenario                 what is planted
  -----------------------  ------------------------------------------------------------------
  demo_business            Business tier, charged twice for this month's invoice, workspace
                           suspended on a billing hold (the brief's worked example)
  demo_enterprise          the same problem for an Enterprise customer (needs approval)
  demo_over_limit          a duplicate charge above the auto-refund limit
  demo_recent_refund       a duplicate charge, plus a refund within the last 90 days
  demo_fraud_review        a duplicate charge on an account in fraud review
  demo_chargeback          a duplicate charge with a chargeback on file
  demo_new_account         a duplicate charge on an account younger than 7 days
  demo_failed_payment      the latest payment failed; subscription past due; workspace held
  demo_mfa_lockout         a user locked out by MFA (for reset_mfa)

Only the simulated systems (crm, billing, subs, entitlements) are touched; the Copilot's own
support data and audit log are never reset by seeding.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

import psycopg

PLANS = [
    # code, name, seat price (cents), min seats, support tier
    ("free", "Free", 0, 1, "free"),
    ("starter", "Starter", 1200, 1, "starter"),
    ("business", "Business", 2500, 5, "business"),
    ("enterprise", "Enterprise", 6000, 25, "enterprise"),
]
_PLAN_BY_TIER = {p[4]: p for p in PLANS}

_COMPANY_A = ["North", "Blue", "Silver", "Bright", "Cedar", "Harbor", "Summit", "Quartz", "Maple",
              "Falcon", "Copper", "River", "Lumen", "Atlas", "Nova", "Pine", "Orbit", "Iron",
              "Coral", "Vertex", "Willow", "Granite", "Echo", "Juniper", "Polar", "Sable"]
_COMPANY_B = ["wind", "field", "stone", "line", "works", "path", "bridge", "point", "gate",
              "light", "forge", "leaf", "peak", "wave", "craft", "shore"]
_COMPANY_C = ["Analytics", "Labs", "Logistics", "Health", "Studio", "Systems", "Foods", "Retail",
              "Media", "Partners", "Robotics", "Energy", "Travel", "Finance", "Learning"]
_FIRST = ["Maya", "Liam", "Sofia", "Noah", "Aisha", "Mateo", "Yuki", "Elena", "Omar", "Priya",
          "Lucas", "Chloe", "Ravi", "Hana", "Jonas", "Amara", "Diego", "Ingrid", "Kofi", "Mei",
          "Tomas", "Zara", "Felix", "Leila", "Arjun", "Nina", "Hugo", "Sara", "Emil", "Ana"]
_LAST = ["Okafor", "Lindqvist", "Garcia", "Tanaka", "Novak", "Haddad", "Rossi", "Kim", "Moreau",
         "Fischer", "Silva", "Patel", "Nguyen", "Kowalski", "Jensen", "Murphy", "Costa", "Weber",
         "Sato", "Ibrahim", "Larsen", "Duarte", "Becker", "Ahmed", "Russo", "Dubois"]
_COUNTRIES = [("US", "en"), ("GB", "en"), ("DE", "de"), ("FR", "fr"), ("ES", "es"), ("BR", "pt"),
              ("NL", "nl"), ("SE", "sv"), ("IN", "en"), ("JP", "ja"), ("MX", "es"), ("IT", "it")]


@dataclass
class _Rows:
    customers: list[tuple] = field(default_factory=list)
    contacts: list[tuple] = field(default_factory=list)
    subscriptions: list[tuple] = field(default_factory=list)
    invoices: list[tuple] = field(default_factory=list)
    charges: list[tuple] = field(default_factory=list)
    refunds: list[tuple] = field(default_factory=list)
    chargebacks: list[tuple] = field(default_factory=list)
    workspaces: list[tuple] = field(default_factory=list)
    users: list[tuple] = field(default_factory=list)


@dataclass
class SeedResult:
    customers: int
    scenarios: dict[str, dict]
    anomalies: dict[str, int]


class _Generator:
    def __init__(self, rng: random.Random, now: datetime) -> None:
        self.rng = rng
        self.now = now
        self.rows = _Rows()
        self._n = {"cus": 1000, "ct": 0, "inv": 0, "ch": 0, "ws": 0}
        self.used_emails: set[str] = set()
        self.used_names: set[str] = set()

    def _id(self, kind: str, prefix: str, width: int = 5) -> str:
        self._n[kind] += 1
        return f"{prefix}-{self._n[kind]:0{width}d}"

    def company_name(self) -> str:
        while True:
            name = (f"{self.rng.choice(_COMPANY_A)}{self.rng.choice(_COMPANY_B)} "
                    f"{self.rng.choice(_COMPANY_C)}")
            if name not in self.used_names:
                self.used_names.add(name)
                return name

    def customer(self, *, tier: str, name: str | None = None, account_status: str = "active",
                 age_days: int | None = None, seats: int | None = None,
                 contacts: list[tuple[str, str, str]] | None = None) -> dict:
        """Create a customer with contacts, subscription, workspace, invoices and charges."""
        rng = self.rng
        cid = self._id("cus", "C", 4)
        name = name or self.company_name()
        self.used_names.add(name)
        country, lang = rng.choice(_COUNTRIES)
        age_days = age_days if age_days is not None else rng.randint(60, 1500)
        created = self.now - timedelta(days=age_days, hours=rng.randint(0, 23))
        self.rows.customers.append((cid, name, tier, account_status, country, lang, created))

        domain = name.split()[0].lower() + ".example"
        if contacts is None:
            contacts = []
            for i in range(rng.randint(1, 4)):
                first, last = rng.choice(_FIRST), rng.choice(_LAST)
                role = "owner" if i == 0 else rng.choice(["admin", "billing", "member"])
                contacts.append((f"{first.lower()}.{last.lower()}@{domain}", f"{first} {last}", role))
        emails = []
        for email, person, role in contacts:
            if email in self.used_emails:
                continue
            self.used_emails.add(email)
            emails.append(email)
            self.rows.contacts.append((self._id("ct", "CT", 5), cid, email, person, role))

        code, _, seat_price, min_seats, _ = _PLAN_BY_TIER[tier]
        seats = seats or max(min_seats, rng.randint(min_seats, min_seats * 4))
        period_start = self._month_start(self.now.date())
        period_end = self._add_months(period_start, 1) - timedelta(days=1)
        sub_id = f"sub_{cid.lower()}"
        self.rows.subscriptions.append(
            (sub_id, cid, code, "active", seats, period_start, period_end))

        wid = self._id("ws", "W", 5)
        self.rows.workspaces.append((wid, cid, f"{name.split()[0]} workspace", "active", None, seats))
        for email in emails:
            self.rows.users.append((email, wid, True, None, "active"))

        invoices: list[dict] = []
        if seat_price:
            months = min(6, max(1, age_days // 30 + 1))
            for back in range(months - 1, -1, -1):
                start = self._add_months(period_start, -back)
                end = self._add_months(start, 1) - timedelta(days=1)
                issued = datetime.combine(start, datetime.min.time(), UTC) + timedelta(hours=6)
                issued = min(max(issued, created + timedelta(minutes=5)),
                             self.now - timedelta(hours=2))
                inv = self.invoice(cid, start, end, seat_price * seats, issued)
                invoices.append(inv)
        return {"customer_id": cid, "name": name, "tier": tier, "contacts": emails,
                "workspace_id": wid, "subscription_id": sub_id, "invoices": invoices}

    def invoice(self, cid: str, start: date, end: date, amount: int, issued: datetime,
                status: str = "paid") -> dict:
        iid = self._id("inv", "INV", 6)
        self.rows.invoices.append((iid, cid, start, end, amount, "USD", status, issued))
        charges = []
        if status == "paid":
            charges.append(self.charge(iid, cid, amount, issued + timedelta(minutes=2)))
        return {"invoice_id": iid, "amount_cents": amount, "issued_at": issued, "charges": charges}

    def charge(self, iid: str, cid: str, amount: int, at: datetime, status: str = "succeeded",
               failure_code: str | None = None) -> str:
        chid = self._id("ch", "ch", 6)
        self.rows.charges.append((chid, iid, cid, amount, "USD", status, failure_code, at))
        return chid

    # Anomalies ---------------------------------------------------------------------------

    def duplicate_charge(self, cust: dict) -> dict:
        inv = cust["invoices"][-1]
        at = min(inv["issued_at"] + timedelta(minutes=rng_minutes(self.rng)),
                 self.now - timedelta(minutes=1))
        dup = self.charge(inv["invoice_id"], cust["customer_id"], inv["amount_cents"], at)
        inv["charges"].append(dup)
        return {"invoice_id": inv["invoice_id"], "amount_cents": inv["amount_cents"],
                "duplicate_charge_id": dup, "original_charge_id": inv["charges"][0]}

    def failed_payment(self, cust: dict) -> dict:
        cid = cust["customer_id"]
        inv = cust["invoices"][-1]
        # Turn the latest paid invoice into a failed one.
        self.rows.invoices = [
            (r[0], r[1], r[2], r[3], r[4], r[5], "failed", r[7]) if r[0] == inv["invoice_id"] else r
            for r in self.rows.invoices]
        self.rows.charges = [
            (r[0], r[1], r[2], r[3], r[4], "failed", "card_declined", r[7])
            if r[1] == inv["invoice_id"] else r for r in self.rows.charges]
        self.rows.subscriptions = [
            (r[0], r[1], r[2], "past_due", *r[4:]) if r[1] == cid else r
            for r in self.rows.subscriptions]
        self.suspend(cust, "billing_hold")
        return {"invoice_id": inv["invoice_id"]}

    def suspend(self, cust: dict, reason: str) -> None:
        wid = cust["workspace_id"]
        self.rows.workspaces = [
            (r[0], r[1], r[2], "suspended", reason, r[5]) if r[0] == wid else r
            for r in self.rows.workspaces]

    def refund(self, cust: dict, days_ago: int, amount: int | None = None) -> None:
        inv = cust["invoices"][0]
        amount = amount or min(inv["amount_cents"], 2500)
        self.rows.refunds.append(
            (f"re_seed{len(self.rows.refunds):05d}", inv["charges"][0], cust["customer_id"],
             amount, "goodwill", self.now - timedelta(days=days_ago)))

    def chargeback(self, cust: dict) -> None:
        inv = cust["invoices"][-2] if len(cust["invoices"]) > 1 else cust["invoices"][-1]
        self.rows.chargebacks.append(
            (f"cb_seed{len(self.rows.chargebacks):04d}", inv["charges"][0], cust["customer_id"],
             "open", self.now - timedelta(days=self.rng.randint(3, 20))))

    @staticmethod
    def _month_start(d: date) -> date:
        return d.replace(day=1)

    @staticmethod
    def _add_months(d: date, months: int) -> date:
        m = d.month - 1 + months
        return d.replace(year=d.year + m // 12, month=m % 12 + 1, day=1)


def rng_minutes(rng: random.Random) -> int:
    return rng.randint(3, 180)


def _scenarios(g: _Generator) -> dict[str, dict]:
    s: dict[str, dict] = {}

    def make(key: str, tier: str, name: str, contact: tuple[str, str, str], **kw) -> dict:
        cust = g.customer(tier=tier, name=name, contacts=[contact], **kw)
        cust["scenario"] = key
        s[key] = cust
        return cust

    c = make("demo_business", "business", "Northwind Analytics",
             ("maya.okafor@northwind.example", "Maya Okafor", "owner"), seats=8)
    c["duplicate"] = g.duplicate_charge(c)
    g.suspend(c, "billing_hold")

    c = make("demo_enterprise", "enterprise", "Globex Robotics",
             ("liam.novak@globex.example", "Liam Novak", "owner"), seats=40)
    c["duplicate"] = g.duplicate_charge(c)
    g.suspend(c, "billing_hold")

    c = make("demo_over_limit", "business", "Initech Logistics",
             ("sofia.garcia@initech.example", "Sofia Garcia", "billing"), seats=60)
    c["duplicate"] = g.duplicate_charge(c)

    c = make("demo_recent_refund", "starter", "Bluebridge Studio",
             ("noah.kim@bluebridge.example", "Noah Kim", "owner"), seats=4)
    c["duplicate"] = g.duplicate_charge(c)
    g.refund(c, days_ago=30)

    c = make("demo_fraud_review", "starter", "Quartzline Retail",
             ("omar.haddad@quartzline.example", "Omar Haddad", "owner"),
             account_status="fraud_review", seats=3)
    c["duplicate"] = g.duplicate_charge(c)

    c = make("demo_chargeback", "business", "Copperpeak Media",
             ("elena.rossi@copperpeak.example", "Elena Rossi", "billing"), seats=6)
    c["duplicate"] = g.duplicate_charge(c)
    g.chargeback(c)

    c = make("demo_new_account", "starter", "Lumenwave Health",
             ("priya.patel@lumenwave.example", "Priya Patel", "owner"), age_days=3, seats=2)
    c["duplicate"] = g.duplicate_charge(c)

    c = make("demo_failed_payment", "business", "Harborgate Foods",
             ("jonas.weber@harborgate.example", "Jonas Weber", "owner"), seats=10)
    c["failed"] = g.failed_payment(c)

    c = make("demo_mfa_lockout", "business", "Maplecraft Learning",
             ("hana.sato@maplecraft.example", "Hana Sato", "admin"), seats=12)
    g.rows.users = [(r[0], r[1], r[2], r[3], "locked") if r[0] == "hana.sato@maplecraft.example"
                    else r for r in g.rows.users]
    return s


def generate(n_customers: int = 300, seed: int = 42, now: datetime | None = None) -> tuple[_Rows, SeedResult]:
    rng = random.Random(seed)
    g = _Generator(rng, now or datetime.now(UTC))
    scenarios = _scenarios(g)

    anomalies = {"duplicate_charge": 0, "failed_payment": 0, "suspended_workspace": 0,
                 "recent_refund": 0, "chargeback": 0, "fraud_review": 0, "new_account": 0}
    tiers = ["free"] * 30 + ["starter"] * 30 + ["business"] * 28 + ["enterprise"] * 12
    for _ in range(max(0, n_customers - len(scenarios))):
        tier = rng.choice(tiers)
        roll = rng.random()
        status = "fraud_review" if roll < 0.015 else "active"
        age = rng.randint(1, 6) if rng.random() < 0.02 else None
        cust = g.customer(tier=tier, account_status=status, age_days=age)
        anomalies["fraud_review"] += status == "fraud_review"
        anomalies["new_account"] += age is not None
        if not cust["invoices"]:
            continue
        r = rng.random()
        if r < 0.05:
            cust["duplicate"] = g.duplicate_charge(cust)
            anomalies["duplicate_charge"] += 1
        elif r < 0.09:
            g.failed_payment(cust)
            anomalies["failed_payment"] += 1
            anomalies["suspended_workspace"] += 1
        elif r < 0.11:
            g.suspend(cust, "seat_limit_exceeded")
            anomalies["suspended_workspace"] += 1
        if rng.random() < 0.03:
            g.refund(cust, days_ago=rng.randint(5, 200))
            anomalies["recent_refund"] += 1
        if rng.random() < 0.015 and len(cust["invoices"]) > 1:
            g.chargeback(cust)
            anomalies["chargeback"] += 1

    result = SeedResult(customers=len(g.rows.customers), scenarios=scenarios, anomalies=anomalies)
    return g.rows, result


def seed_database(conninfo: str, n_customers: int = 300, seed: int = 42,
                  now: datetime | None = None) -> SeedResult:
    """Replace all data in the simulated systems with a freshly generated world."""
    rows, result = generate(n_customers, seed, now)
    with psycopg.connect(conninfo) as conn, conn.transaction():
        conn.execute(
            "TRUNCATE crm.customers, crm.contacts, subs.plans, subs.subscriptions, "
            "billing.invoices, billing.charges, billing.refunds, billing.credits, "
            "billing.chargebacks, entitlements.workspaces, entitlements.users, "
            "billing.idempotency_keys, subs.idempotency_keys, entitlements.idempotency_keys "
            "CASCADE")
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO subs.plans VALUES (%s, %s, %s, %s, %s)", PLANS)
            cur.executemany("INSERT INTO crm.customers VALUES (%s, %s, %s, %s, %s, %s, %s)",
                            rows.customers)
            cur.executemany("INSERT INTO crm.contacts VALUES (%s, %s, %s, %s, %s)", rows.contacts)
            cur.executemany(
                "INSERT INTO subs.subscriptions (id, customer_id, plan_code, status, seats, "
                "current_period_start, current_period_end) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                rows.subscriptions)
            cur.executemany("INSERT INTO billing.invoices VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                            rows.invoices)
            cur.executemany("INSERT INTO billing.charges VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                            rows.charges)
            cur.executemany("INSERT INTO billing.refunds VALUES (%s, %s, %s, %s, %s, %s)",
                            rows.refunds)
            cur.executemany("INSERT INTO billing.chargebacks VALUES (%s, %s, %s, %s, %s)",
                            rows.chargebacks)
            cur.executemany(
                "INSERT INTO entitlements.workspaces (id, customer_id, name, status, "
                "suspended_reason, seats) VALUES (%s, %s, %s, %s, %s, %s)", rows.workspaces)
            cur.executemany("INSERT INTO entitlements.users VALUES (%s, %s, %s, %s, %s)", rows.users)
    return result
