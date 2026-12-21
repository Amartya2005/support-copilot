"""Settings, read from environment variables (and a .env file in development)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Connection used by the API and worker: the restricted copilot_app role.
    database_url: str = "postgresql://copilot_app:app@localhost:5432/copilot"
    # Connection used only by `copilot migrate` and `copilot seed`.
    owner_database_url: str = "postgresql://copilot_owner:owner@localhost:5432/copilot"
    # Connection used by the simulated company systems: the mock_systems role.
    mock_database_url: str = "postgresql://mock_systems:mock@localhost:5432/copilot"

    # Role passwords the migration runner sets. Change them outside a demo.
    app_db_password: str = "app"
    mock_db_password: str = "mock"

    # Simulated company systems, reached only through adapters.
    mock_systems_url: str = "http://localhost:8100"
    adapter_timeout_seconds: float = 3.0
    adapter_max_attempts: int = 3
    circuit_failure_threshold: int = 5
    circuit_reset_seconds: float = 30.0

    # Schema migrations and grants applied by `copilot migrate`.
    db_dir: Path = PROJECT_ROOT / "db"

    # Intake.
    sla_config_path: Path = PROJECT_ROOT / "config" / "sla.yaml"
    # ISO 639-1 codes the language detector chooses between. Fewer languages make
    # detection faster and more accurate on short messages.
    detect_languages: list[str] = Field(
        default=["en", "de", "fr", "es", "it", "pt", "nl", "sv", "da", "nb", "fi", "pl",
                 "cs", "tr", "ru", "uk", "ar", "hi", "ja", "ko", "zh", "id", "vi"]
    )
    language_min_confidence: float = 0.5
    # A customer reply to a resolved ticket within this window reopens it; later replies
    # start a new ticket.
    reopen_window_days: int = 7

    # Models (milestone 2). Ollama serves chat and embeddings in development; the reranker
    # is a text-embeddings-inference server.
    llm_base_url: str = "http://localhost:11434"
    embeddings_base_url: str | None = None  # defaults to llm_base_url
    reranker_url: str = "http://localhost:8080"
    # "tei": text-embeddings-inference (POST /rerank). "llama_cpp": llama.cpp's server with
    # --reranking (POST /v1/rerank), for ARM machines; its raw logits are mapped through a
    # sigmoid unless reranker_raw_scores is set.
    reranker_backend: Literal["tei", "llama_cpp"] = "tei"
    reranker_raw_scores: bool = False
    models_config_path: Path = PROJECT_ROOT / "config" / "models.yaml"
    routing_config_path: Path = PROJECT_ROOT / "config" / "routing.yaml"
    prompts_dir: Path = PROJECT_ROOT / "prompts"
    knowledge_dir: Path = PROJECT_ROOT / "knowledge"
    triage_examples_path: Path = PROJECT_ROOT / "data" / "triage_examples.jsonl"

    # Policy (milestone 3): Open Policy Agent, loaded with the files in policy_dir.
    opa_url: str = "http://localhost:8181"
    policy_dir: Path = PROJECT_ROOT / "policies" / "copilot"

    # Staff sign-in (milestone 4). Tokens are HS256 JWTs signed with jwt_secret. Unset, the
    # API makes a random secret at start-up: safe, but tokens die with the process and several
    # API processes would not accept each other's tokens. Set it (32+ random bytes) to run.
    jwt_secret: str | None = None
    jwt_ttl_minutes: int = 480
    # Failed sign-ins allowed per email, and per client address, in the window; then sign-in
    # waits for the window to move on.
    sign_in_max_failures: int = 10
    sign_in_window_seconds: int = 900
    # Approvals expire with the ticket's SLA, but never sooner than this after they are asked.
    approval_min_window_minutes: int = 60
    # Who is asked when an approval expires unanswered.
    approval_escalation_role: str = "manager"

    # Worker.
    worker_queue: str = "tickets"
    # Replies, follow-ups and SLA timers run on their own queue, so a slow model call never
    # delays a reply that is ready to go.
    outbound_queue: str = "outbound"

    # Email (milestone 5). Replies go out through SMTP: Mailpit in the demo, any relay in
    # production. support_address is the From of every reply and the inbox the poller reads.
    support_address: str = "support@copilot.example"
    support_name: str = "The Support Team"
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_starttls: bool = False
    smtp_timeout_seconds: float = 10.0
    # Inbound email: "off", "mailpit" (the demo inbox's API) or "imap" (a real mailbox).
    inbound_email: Literal["off", "mailpit", "imap"] = "off"
    mailpit_url: str = "http://localhost:8025"
    imap_host: str | None = None
    imap_port: int = 993
    imap_username: str | None = None
    imap_password: str | None = None
    imap_folder: str = "INBOX"
    inbound_batch_size: int = 50

    # SLA timers (milestone 5): warnings at 50% and 80% of the window; at 100% the ticket's
    # priority goes up one step and it is handed to this queue.
    sla_breach_queue: str = "support_lead"

    # Follow-ups (milestone 5): a resolved ticket with no reply from the customer for this
    # long is closed; a restored workspace is checked again after access_check_minutes.
    follow_up_quiet_hours: int = 72
    access_check_minutes: int = 60

    # Tracing (milestone 6). With all three set, runs are traced to Langfuse; unset, tracing
    # is off and nothing leaves the process. The keys are the project's API keys.
    langfuse_host: str | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    # Where people open Langfuse (for trace links in the console), if not langfuse_host.
    langfuse_public_url: str | None = None
    langfuse_project_id: str | None = None
    langfuse_environment: str | None = "development"

    # Console (milestone 6): the browser origins allowed to call the API, when the console is
    # served from another origin (Vite's dev server). Behind Caddy it is the same origin.
    console_origins: list[str] = Field(default=[])


@lru_cache
def get_settings() -> Settings:
    return Settings()
