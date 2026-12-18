# SaaS Support Ops Copilot

A support copilot built from open-source parts that runs on one machine. **The LLM proposes,
deterministic code decides, and Postgres records everything.** Models read, classify and draft.
Typed proposals go through Open Policy Agent, and the only thing that can change a
customer's account is an executor that holds an `allow` decision or a matching approval.

The design document is *SaaS Support Ops Copilot: Zero-Cost Open-Source Architecture*.
This repository follows its build order.

| Milestone | Scope | Status |
|---|---|---|
| 1. Foundations | Compose stack, Postgres schemas, simulated systems with seeded data, append-only audit log, intake API | **done** |
| 2. Read-only happy path | LangGraph: triage, customer context, hybrid retrieval, cited draft, grounding check | next |
| 3. Actions and policy | Typed proposals, OPA rules with tests, idempotent executor, auto-resolution | |
| 4. Human in the loop | `interrupt()` approvals, approval inbox, escalation briefs, JWT roles | |
| 5. Breadth | Multi-issue fan-out, IMAP/Mailpit and chat channels, SLA timers, follow-ups | |
| 6. Visibility | Langfuse tracing, Presidio masking, metric views, timeline, analytics | |
| 7. Proof | Evaluation set, injection tests, threshold tuning, recorded demo | |

## What milestone 1 gives you

- **One Postgres database for everything** (`db/migrations`): the simulated company systems
  (`crm`, `billing`, `subs`, `entitlements`), the Copilot's own `support` data, the `kb`
  schema (pgvector HNSW and full-text indexes), the `audit` log, and the Procrastinate job
  queue.
- **Three database roles.** The owner runs migrations. `copilot_app` (API and worker)
  cannot read the company systems at all and can only INSERT and SELECT on the audit log.
  `mock_systems` sees only its own schemas.
- **Audit trail** (`0005_audit.sql`): one hash chain per ticket. Sequence numbers and
  hashes are assigned by a trigger inside the writing transaction. UPDATE, DELETE and
  TRUNCATE are refused for every role, the owner included. `audit.verify_chain()` finds
  edits, gaps and deletions, and a nightly worker job re-walks every chain and records
  the result.
- **Simulated company systems** (`copilot.mock_systems`): HTTP APIs with
  `Idempotency-Key` on every write (a repeated key replays the first response, and a key
  reused with a different body is refused), plus fault injection (latency, error rate,
  and failure *after* a write committed).
- **Seeded world** (`copilot seed`): 300 deterministic customers with planted anomalies,
  and named scenario customers for the demo and the evaluation set (see below).
- **Intake** (`copilot.intake`): web form, email and chat become one canonical ticket. The
  tier comes from a CRM lookup, never from the text. Language detection uses Lingua and the
  SLA deadline comes from `config/sla.yaml`. Email replies are threaded by
  In-Reply-To/References or a `[T-000123]` subject tag, but only for the same contact or
  customer. Re-delivered mail is a no-op, and a resolved ticket reopens within 7 days. The
  ticket, message, audit event and processing job **commit in one transaction**.
- **Adapters** with per-call timeouts, retries with exponential backoff and jitter, and a
  circuit breaker. Every failure surfaces as an explicit `AdapterUnavailable` with a
  reason. If the CRM is down, intake still creates the ticket with an `unknown` tier and
  records why.
- **Policy skeleton**: OPA runs a deny-by-default policy, so nothing is ever allowed
  until milestone 3 writes a rule that allows it.

## Run it with Docker Compose

```bash
cp .env.example .env            # then change the passwords
docker compose up -d --build    # postgres, migrate, api, worker, mock-systems, opa, ollama, mailpit
docker compose run --rm migrate copilot seed
```

API docs: http://localhost:8000/docs · simulated systems: http://localhost:8100/docs ·
Mailpit: http://localhost:8025

## Run it without Docker (development)

Needs Python 3.12+, [uv](https://docs.astral.sh/uv/), and Postgres 16+ with pgvector.

```bash
uv sync
createdb copilot                      # owned by a superuser such as copilot_owner
export OWNER_DATABASE_URL=postgresql://copilot_owner:owner@localhost:5432/copilot
uv run copilot migrate
uv run copilot seed
uv run uvicorn copilot.mock_systems.app:app --port 8100 &
uv run uvicorn copilot.api.main:app --port 8000 &
uv run procrastinate --app=copilot.queue.app worker --queues=tickets,maintenance
```

## Try the worked example

```bash
curl -s -XPOST localhost:8000/v1/intake/web-form -H 'content-type: application/json' -d '{
  "email": "maya.okafor@northwind.example",
  "subject": "Charged twice, no access",
  "message": "I was charged twice this month and my team cannot access the dashboard"}'

curl -s localhost:8000/v1/tickets/T-000001/audit     # received event, hash chain verified
```

The ticket shows Business tier (looked up in the CRM), English, and an SLA 8 hours out.
A `process_ticket` job was queued in the same transaction. Seeded scenario customers:

| Scenario | Contact | Planted state |
|---|---|---|
| `demo_business` | maya.okafor@northwind.example | Business; this month charged twice; workspace on billing hold |
| `demo_enterprise` | liam.novak@globex.example | Same problem, Enterprise tier (needs approval) |
| `demo_over_limit` | sofia.garcia@initech.example | Duplicate charge above the auto-refund limit |
| `demo_recent_refund` | noah.kim@bluebridge.example | Duplicate charge, refund in the last 90 days |
| `demo_fraud_review` | omar.haddad@quartzline.example | Duplicate charge, account in fraud review |
| `demo_chargeback` | elena.rossi@copperpeak.example | Duplicate charge, chargeback on file |
| `demo_new_account` | priya.patel@lumenwave.example | Duplicate charge, account younger than 7 days |
| `demo_failed_payment` | jonas.weber@harborgate.example | Payment failed, subscription past due, workspace held |
| `demo_mfa_lockout` | hana.sato@maplecraft.example | User locked out by MFA |

Break things on demand:

```bash
curl -XPUT localhost:8100/_faults/crm -H 'content-type: application/json' -d '{"error_rate": 1.0}'
curl -XPUT localhost:8100/_faults/billing -H 'content-type: application/json' -d '{"error_after_write_rate": 1.0}'
curl -XDELETE localhost:8100/_faults
```

Check the audit log at any time with `uv run copilot verify-audit`. It exits non-zero if
any chain is broken.

## Tests

```bash
uv run pytest                    # needs a local Postgres with pgvector; see tests/conftest.py
docker run --rm -v "$PWD/policies:/policies:ro" openpolicyagent/opa:1.23.3 test /policies -v
```

The tests create and drop a throwaway database. They cover the audit chain (forged
fields ignored, edits and deletions detected, 25 concurrent writers, permissions and
triggers), intake (CRM facts, ignoring customer claims, CRM outage, threading, dedup,
hijack attempts, reopen, one transaction), idempotent refunds including the
hidden-success retry, adapter retries and the circuit breaker, SLA, language detection,
and the seeded world.

## Layout

```
config/sla.yaml              SLA minutes by tier and priority
db/migrations/               numbered SQL migrations (schemas, roles, audit triggers)
db/grants.sql                privileges, re-applied after every migration run
policies/                    OPA policies and their tests
src/copilot/
  adapters/                  HTTP adapters to company systems (retries, circuit breaker)
  api/main.py                FastAPI: intake and ticket/audit read endpoints
  intake/                    canonical tickets, threading, language, SLA
  mock_systems/              simulated CRM, billing, subs, entitlements + fault injection
  audit.py                   audit writer and chain verification
  queue.py                   Procrastinate app and in-transaction defer
  seed.py                    deterministic synthetic world with planted scenarios
  worker/tasks.py            process_ticket (graph in M2), nightly audit verification
tests/
```
