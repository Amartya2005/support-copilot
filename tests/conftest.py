"""Test fixtures: a throwaway database per test session, migrated and seeded, and the API and
simulated systems wired together in-process.

Needs a Postgres server with pgvector. Point TEST_ADMIN_URL at a superuser connection
(default: the local copilot_owner on localhost:5432).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator
from urllib.parse import urlsplit, urlunsplit

import httpx
import psycopg
import pytest
from asgi_lifespan import LifespanManager
from psycopg.rows import dict_row

from copilot.config import Settings, get_settings
from copilot.migrate import run_migrations
from copilot.seed import SeedResult, seed_database

ADMIN_URL = os.environ.get("TEST_ADMIN_URL",
                           "postgresql://copilot_owner:owner@localhost:5432/postgres")


def _with_db(url: str, dbname: str, user: str | None = None, password: str | None = None) -> str:
    parts = urlsplit(url)
    netloc = parts.netloc
    if user:
        host = netloc.split("@", 1)[-1]
        netloc = f"{user}:{password}@{host}"
    return urlunsplit((parts.scheme, netloc, f"/{dbname}", parts.query, parts.fragment))


@pytest.fixture(scope="session")
def settings() -> Iterator[Settings]:
    dbname = f"copilot_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{dbname}"')
    s = Settings(
        owner_database_url=_with_db(ADMIN_URL, dbname),
        database_url=_with_db(ADMIN_URL, dbname, "copilot_app", "app-test"),
        mock_database_url=_with_db(ADMIN_URL, dbname, "mock_systems", "mock-test"),
        app_db_password="app-test",
        mock_db_password="mock-test",
        mock_systems_url="http://systems",
        adapter_timeout_seconds=2.0,
        circuit_failure_threshold=1000,  # tests exercise the breaker on its own
    )
    run_migrations(s)
    # Code that reads settings from the environment (worker tasks) sees the test database.
    saved = {k: os.environ.get(k) for k in ("DATABASE_URL",)}
    os.environ["DATABASE_URL"] = s.database_url
    get_settings.cache_clear()
    try:
        yield s
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        get_settings.cache_clear()
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE "{dbname}" WITH (FORCE)')


@pytest.fixture(scope="session")
def world(settings: Settings) -> SeedResult:
    return seed_database(settings.owner_database_url, n_customers=60, seed=7)


@pytest.fixture
def owner(settings: Settings) -> Iterator[psycopg.Connection]:
    with psycopg.connect(settings.owner_database_url, autocommit=True, row_factory=dict_row) as c:
        yield c


@pytest.fixture
def app_conn(settings: Settings) -> Iterator[psycopg.Connection]:
    with psycopg.connect(settings.database_url, autocommit=True, row_factory=dict_row) as c:
        yield c


@pytest.fixture
async def systems(settings: Settings, world: SeedResult):
    """The simulated company systems, with a fault injector the test controls."""
    from copilot.mock_systems.app import create_app
    from copilot.mock_systems.faults import FaultInjector

    faults = FaultInjector(seed=1)
    app = create_app(settings, faults)
    async with LifespanManager(app) as manager:
        yield manager.app, faults


@pytest.fixture
async def systems_client(systems) -> AsyncIterator[httpx.AsyncClient]:
    app, _ = systems
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://systems") as client:
        yield client


@pytest.fixture
def faults(systems):
    return systems[1]


@pytest.fixture
async def api(settings: Settings, systems) -> AsyncIterator[httpx.AsyncClient]:
    from copilot.api.main import create_app

    systems_app, _ = systems
    app = create_app(settings, systems_transport=httpx.ASGITransport(app=systems_app),
                     adapter_backoff=0)
    async with LifespanManager(app) as manager:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=manager.app),
                                     base_url="http://api") as client:
            # Signed in as an agent; tests that need no or other credentials use `sign_in`.
            email, password = make_staff(settings, ["agent"])
            client.headers["authorization"] = await bearer(client, email, password)
            yield client


STAFF_PASSWORD = "correct horse battery"


def make_staff(settings: Settings, roles: list[str], name: str = "Test Person") -> tuple[str, str]:
    """A new staff account with these roles; returns (email, password)."""
    from copilot.auth import add_staff_sync

    email = unique_email("staff")
    with psycopg.connect(settings.owner_database_url, row_factory=dict_row) as conn:
        add_staff_sync(conn, email=email, name=name, roles=roles, password=STAFF_PASSWORD)
    return email, STAFF_PASSWORD


async def bearer(client: httpx.AsyncClient, email: str, password: str) -> str:
    r = await client.post("/v1/auth/token", json={"email": email, "password": password},
                          headers={"authorization": ""})
    assert r.status_code == 200, r.text
    return f"Bearer {r.json()['access_token']}"


@pytest.fixture
def sign_in(api, settings):
    """sign_in(["billing_approver"]) -> (email, headers) for a new staff member."""
    async def make(roles: list[str]) -> tuple[str, dict]:
        email, password = make_staff(settings, roles)
        return email, {"authorization": await bearer(api, email, password)}
    return make


@pytest.fixture(scope="session")
async def kb(settings: Settings):
    """The help center and triage examples indexed with the hashing embedder."""
    from copilot.kb.ingest import ingest_knowledge, ingest_triage_examples
    from tests.fakes import HashEmbedder

    embedder = HashEmbedder()
    async with await psycopg.AsyncConnection.connect(settings.database_url, row_factory=dict_row,
                                                     autocommit=True) as conn:
        knowledge = await ingest_knowledge(conn, embedder, settings.knowledge_dir)
        examples = await ingest_triage_examples(conn, embedder, settings.triage_examples_path)
    return knowledge, examples


def unique_email(prefix: str = "user") -> str:
    return f"{prefix}.{uuid.uuid4().hex[:10]}@nowhere.example"


@pytest.fixture(scope="session")
def opa_url() -> Iterator[str]:
    """A real OPA server loaded with the repository's policies (skipped without the binary)."""
    import shutil
    import socket
    import subprocess
    import time

    from copilot.config import PROJECT_ROOT

    binary = shutil.which("opa")
    if not binary:
        pytest.skip("opa binary not on PATH")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([binary, "run", "--server", "--addr", f"127.0.0.1:{port}",
                             "--log-level", "error", str(PROJECT_ROOT / "policies")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(f"{url}/health", timeout=0.5).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.05)
        else:
            raise RuntimeError("OPA did not start")
        yield url
    finally:
        proc.terminate()
        proc.wait(5)


@pytest.fixture
async def policy(opa_url, settings):
    from copilot.policy.client import PolicyClient, policy_version

    async with httpx.AsyncClient() as http:
        yield PolicyClient(http, opa_url, version=policy_version(settings.policy_dir), backoff=0)


@pytest.fixture
async def chat():
    from tests.fakes import ScriptedChat, default_briefs
    return ScriptedChat(on_empty=default_briefs)


@pytest.fixture
async def runner(settings, systems, kb, chat, policy):
    """The case graph with real Postgres, simulated systems and OPA, and scripted models."""
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    from copilot.adapters import build_adapters
    from copilot.db import open_pool
    from copilot.graph.deps import Deps, load_prompts
    from copilot.graph.runner import CaseRunner, checkpoint_serde
    from copilot.intake.sla import SlaPolicy
    from copilot.llm.config import ModelsConfig, RoutingConfig
    from copilot.llm.structured import StructuredLLM
    from tests.fakes import HashEmbedder, OverlapReranker

    systems_app, _ = systems
    deps = Deps(
        settings=settings,
        pool=await open_pool(settings.database_url),
        adapters=build_adapters(settings, transport=httpx.ASGITransport(app=systems_app),
                                backoff_multiplier=0),
        llm=StructuredLLM(chat, ModelsConfig.from_file(settings.models_config_path)),
        embedder=HashEmbedder(),
        reranker=OverlapReranker(),
        routing=RoutingConfig.from_file(settings.routing_config_path),
        sla=SlaPolicy.from_file(settings.sla_config_path),
        prompts=load_prompts(settings.prompts_dir),
        policy=policy,
    )
    async with AsyncPostgresSaver.from_conn_string(settings.database_url, serde=checkpoint_serde()) as saver:
        yield CaseRunner(deps, saver)
    await deps.aclose()


@pytest.fixture
async def pool(settings: Settings):
    """A connection pool on the application role, for code that runs outside a request."""
    from copilot.db import open_pool

    p = await open_pool(settings.database_url, max_size=4)
    yield p
    await p.close()


@pytest.fixture
async def adapters(settings: Settings, systems):
    from copilot.adapters import build_adapters

    a = build_adapters(settings, transport=httpx.ASGITransport(app=systems[0]), backoff_multiplier=0)
    yield a
    await a.aclose()
