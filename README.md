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
| 2. Read-only happy path | LangGraph: triage, customer context, hybrid retrieval, cited draft, grounding check | **done** |
| 3. Actions and policy | Typed proposals, OPA rules with tests, idempotent executor, auto-resolution | next |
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

## What milestone 2 adds

One issue per ticket, read-only: the copilot drafts a cited reply for a person to review and
changes nothing in any account.

```
load_case → triage → customer_context → retrieve → resolve → grounding_check → save_draft
              │              │              │          │            │  ↺ redraft once
              └──────────────┴──────────────┴──────────┴────────────┴──→ escalate
```

- **Case graph** (`copilot.graph`): LangGraph with one typed Pydantic state, checkpointed to
  Postgres after every node (`AsyncPostgresSaver`). A run is a row in `support.case_runs`
  and a thread `ticket:<id>:run:<n>`. If a worker dies or a model server is down, the job
  retries with backoff and **resumes from the last checkpoint**, so triage, audit events and
  model calls are not repeated. When retries run out, the ticket goes to a person.
- **Only two nodes call a generative model.** Triage (Qwen3.5 4B, 9B fallback) returns
  typed issues; resolution (Qwen3.5 9B, thinking on) returns a draft. Structured output is
  grammar-constrained by the JSON schema. A failed parse gets one repair attempt with the
  validation error, then the fallback model, then the ticket is escalated. Every call is
  logged in `support.model_calls`.
- **Routing is code** (`graph/routing.py`): security first, then multi-issue (fan-out comes
  in milestone 5), then a **kNN check**: if triage disagrees with the majority of the 7
  closest labelled examples, confidence is low. Account questions need an identified
  customer and the systems that answer them; weak evidence (reranker score below 0.35)
  escalates. Thresholds live in `config/routing.yaml`.
- **Facts are looked up.** Customer context comes from the CRM, billing, subscription and
  entitlement APIs in parallel. An unreachable system is recorded as unavailable, never
  guessed.
- **Hybrid retrieval** (`kb/search.py`): pgvector top 30 and Postgres full-text top 30,
  filtered by product area and plan, fused with reciprocal rank fusion and reranked by
  bge-reranker-v2-m3; the category's policy document is always included. Help-center
  articles live as Markdown in `knowledge/` with front matter; `copilot ingest`
  re-indexes only changed files and keeps each document's git blob id as its version.
- **Grounding check in code** (`graph/grounding.py`): the draft must cite, every citation
  must be retrieved evidence or a customer system that was actually fetched, every sentence
  with an amount, date, invoice/charge/workspace id or plan name needs a citation, and every
  such value must exist in the customer's records or the evidence. A failed draft is
  redrafted once with the checker's reasons, then escalated.
- **Drafts are stored, never sent** (`support.drafts`, status `draft_ready`), with the
  document versions they relied on in the audit event. `GET /v1/tickets/{ref}` shows the
  draft with citations removed and the reviewer's copy with them.
- **Prompts are versioned files** (`prompts/triage.v1.md`, `prompts/resolution.v1.md`); the
  ticket text reaches the model only inside `<ticket>` delimiters, as data.

## Run it with Docker Compose

```bash
cp .env.example .env            # then change the passwords
docker compose up -d --build    # postgres, migrate, api, worker, mock-systems, opa, ollama, reranker, mailpit
docker compose run --rm migrate copilot seed
docker compose exec ollama ollama pull qwen3.5:4b
docker compose exec ollama ollama pull qwen3.5:9b
docker compose exec ollama ollama pull bge-m3
docker compose run --rm worker copilot ingest    # index knowledge/ and the triage examples
```

The models are set in `config/models.yaml`. To serve them with vLLM instead of Ollama, set
`backend: openai` there and point `LLM_BASE_URL` at the vLLM server's `/v1`.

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
ollama pull qwen3.5:4b && ollama pull qwen3.5:9b && ollama pull bge-m3
docker run -d -p 8080:80 ghcr.io/huggingface/text-embeddings-inference:cpu-latest \
  --model-id BAAI/bge-reranker-v2-m3                  # the reranker
uv run copilot ingest
uv run procrastinate --app=copilot.queue.app worker --queues=tickets,maintenance
```

`uv run copilot run-ticket <id>` runs the graph for one ticket in the foreground, without
the worker, which is handy for debugging.

## Try the worked example

```bash
curl -s -XPOST localhost:8000/v1/intake/web-form -H 'content-type: application/json' -d '{
  "email": "maya.okafor@northwind.example",
  "subject": "Charged twice, no access",
  "message": "I was charged twice this month and my team cannot access the dashboard"}'

curl -s localhost:8000/v1/tickets/T-000001          # status draft_ready, with the draft
curl -s localhost:8000/v1/tickets/T-000001/audit    # received → classified → … → drafted, chain verified
```

The ticket shows Business tier (looked up in the CRM), English, and an SLA 8 hours out. The
worker triages it, fetches Maya's invoices, retrieves the refund policy and the
duplicate-charge article, and stores a draft that cites both. This message raises two
issues (the charge and the access problem), so triage will normally split it and milestone 2
escalates it as multi-issue; send only the billing sentence to see a draft.
Seeded scenario customers:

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

Milestone 2 tests run the real graph against the real database and simulated systems, with
deterministic stand-ins for the models (`tests/fakes.py`: a hashing embedder, a word-overlap
reranker and a scripted chat model). They cover the happy path to a cited draft, security,
multi-issue, kNN disagreement, a billing outage, an unknown sender, weak evidence, an
invented amount caught and redrafted, grounding failing twice, triage repair and fallback,
triage that never validates, crash and resume from the checkpoint, and exhausted retries.
Unit tests cover the grounding check, chunking, routing gates, the structured-output
ladder, incremental ingestion, and the wire format of the Ollama, vLLM and TEI clients.

## Layout

```
config/sla.yaml              SLA minutes by tier and priority
config/models.yaml           models per role, fallback, thinking, backend (ollama | openai)
config/routing.yaml          confidence thresholds, per-category policy and required systems
data/triage_examples.jsonl   labelled tickets for the kNN confidence check
knowledge/                   help-center articles, runbooks and policies (Markdown)
prompts/                     versioned prompts
db/migrations/               numbered SQL migrations (schemas, roles, audit triggers)
db/grants.sql                privileges, re-applied after every migration run
policies/                    OPA policies and their tests
src/copilot/
  adapters/                  HTTP adapters to company systems (retries, circuit breaker)
  graph/                     LangGraph case graph: state, nodes, routing, grounding, runner
  kb/                        knowledge ingestion and hybrid search
  llm/                       model clients (Ollama, OpenAI-compatible, TEI) and typed calls
  api/main.py                FastAPI: intake and ticket/audit read endpoints
  intake/                    canonical tickets, threading, language, SLA
  mock_systems/              simulated CRM, billing, subs, entitlements + fault injection
  audit.py                   audit writer and chain verification
  queue.py                   Procrastinate app and in-transaction defer
  seed.py                    deterministic synthetic world with planted scenarios
  worker/tasks.py            process_ticket (runs the case graph), nightly audit verification
tests/
```
