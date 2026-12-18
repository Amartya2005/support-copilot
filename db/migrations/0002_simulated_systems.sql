-- The simulated company systems: CRM, billing, subscriptions and entitlements.
--
-- Each schema stands in for a separate system that the Copilot reaches only through its
-- adapter (HTTP, served by the mock-systems service). Swapping one for a real API later
-- means writing a new adapter, without touching the agents.

CREATE SCHEMA IF NOT EXISTS crm;
CREATE SCHEMA IF NOT EXISTS billing;
CREATE SCHEMA IF NOT EXISTS subs;
CREATE SCHEMA IF NOT EXISTS entitlements;

-- CRM ---------------------------------------------------------------------------------

CREATE TABLE crm.customers (
    id                 text PRIMARY KEY,
    name               text NOT NULL,
    tier               text NOT NULL CHECK (tier IN ('free', 'starter', 'business', 'enterprise')),
    account_status     text NOT NULL DEFAULT 'active'
                       CHECK (account_status IN ('active', 'fraud_review', 'closed')),
    country            text,
    preferred_language text,
    created_at         timestamptz NOT NULL
);

CREATE TABLE crm.contacts (
    id          text PRIMARY KEY,
    customer_id text NOT NULL REFERENCES crm.customers (id),
    email       text NOT NULL,
    name        text NOT NULL,
    role        text NOT NULL DEFAULT 'member' CHECK (role IN ('owner', 'admin', 'billing', 'member'))
);
CREATE UNIQUE INDEX contacts_email_key ON crm.contacts (lower(email));
CREATE INDEX contacts_customer_idx ON crm.contacts (customer_id);

-- Subscriptions -----------------------------------------------------------------------

CREATE TABLE subs.plans (
    code                 text PRIMARY KEY,
    name                 text NOT NULL,
    seat_price_cents     integer NOT NULL CHECK (seat_price_cents >= 0),
    min_seats            integer NOT NULL DEFAULT 1,
    support_tier         text NOT NULL
);

CREATE TABLE subs.subscriptions (
    id                   text PRIMARY KEY,
    customer_id          text NOT NULL UNIQUE,
    plan_code            text NOT NULL REFERENCES subs.plans (code),
    status               text NOT NULL CHECK (status IN ('trialing', 'active', 'past_due', 'canceled')),
    seats                integer NOT NULL CHECK (seats > 0),
    current_period_start date NOT NULL,
    current_period_end   date NOT NULL,
    updated_at           timestamptz NOT NULL DEFAULT now()
);

-- Billing -----------------------------------------------------------------------------

CREATE TABLE billing.invoices (
    id            text PRIMARY KEY,
    customer_id   text NOT NULL,
    period_start  date NOT NULL,
    period_end    date NOT NULL,
    amount_cents  integer NOT NULL CHECK (amount_cents >= 0),
    currency      text NOT NULL DEFAULT 'USD',
    status        text NOT NULL CHECK (status IN ('open', 'paid', 'failed', 'void')),
    issued_at     timestamptz NOT NULL
);
CREATE INDEX invoices_customer_idx ON billing.invoices (customer_id, issued_at DESC);

CREATE TABLE billing.charges (
    id            text PRIMARY KEY,
    invoice_id    text NOT NULL REFERENCES billing.invoices (id),
    customer_id   text NOT NULL,
    amount_cents  integer NOT NULL CHECK (amount_cents > 0),
    currency      text NOT NULL DEFAULT 'USD',
    status        text NOT NULL CHECK (status IN ('succeeded', 'failed')),
    failure_code  text,
    created_at    timestamptz NOT NULL
);
CREATE INDEX charges_customer_idx ON billing.charges (customer_id, created_at DESC);
CREATE INDEX charges_invoice_idx ON billing.charges (invoice_id);

CREATE TABLE billing.refunds (
    id               text PRIMARY KEY,
    charge_id        text NOT NULL REFERENCES billing.charges (id),
    customer_id      text NOT NULL,
    amount_cents     integer NOT NULL CHECK (amount_cents > 0),
    reason           text NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX refunds_customer_idx ON billing.refunds (customer_id, created_at DESC);

CREATE TABLE billing.credits (
    id               text PRIMARY KEY,
    customer_id      text NOT NULL,
    amount_cents     integer NOT NULL CHECK (amount_cents > 0),
    reason           text NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE billing.chargebacks (
    id           text PRIMARY KEY,
    charge_id    text NOT NULL REFERENCES billing.charges (id),
    customer_id  text NOT NULL,
    status       text NOT NULL CHECK (status IN ('open', 'won', 'lost')),
    created_at   timestamptz NOT NULL
);

-- Entitlements ------------------------------------------------------------------------

CREATE TABLE entitlements.workspaces (
    id               text PRIMARY KEY,
    customer_id      text NOT NULL,
    name             text NOT NULL,
    status           text NOT NULL CHECK (status IN ('active', 'suspended')),
    suspended_reason text,
    seats            integer NOT NULL CHECK (seats > 0),
    updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX workspaces_customer_idx ON entitlements.workspaces (customer_id);

CREATE TABLE entitlements.users (
    email          text PRIMARY KEY,
    workspace_id   text NOT NULL REFERENCES entitlements.workspaces (id),
    mfa_enabled    boolean NOT NULL DEFAULT true,
    mfa_reset_at   timestamptz,
    status         text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'locked'))
);

-- Idempotency for every write endpoint of the simulated systems ------------------------
-- Real payment APIs remember an Idempotency-Key and replay the first response. The
-- simulated ones do the same, so a retried refund can never pay out twice.

CREATE TABLE billing.idempotency_keys (
    key           text PRIMARY KEY,
    endpoint      text NOT NULL,
    request_hash  text NOT NULL,
    status_code   integer NOT NULL,
    response      jsonb NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE subs.idempotency_keys (LIKE billing.idempotency_keys INCLUDING ALL);
CREATE TABLE entitlements.idempotency_keys (LIKE billing.idempotency_keys INCLUDING ALL);
