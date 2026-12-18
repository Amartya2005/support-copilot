"""Applies schema migrations, role passwords, the Procrastinate schema and grants.

Runs as the database owner. Each migration file runs in its own transaction and is
recorded in public.schema_migrations, so running this twice is safe.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import psycopg
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from procrastinate.schema import SchemaManager
from psycopg import sql

from copilot.config import Settings

log = logging.getLogger(__name__)


def run_migrations(settings: Settings, conninfo: str | None = None) -> list[str]:
    """Bring the database up to date. Returns the names of migrations applied now."""
    db_dir = Path(settings.db_dir)
    applied_now: list[str] = []
    with psycopg.connect(conninfo or settings.owner_database_url, autocommit=True) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS public.schema_migrations (
                name       text PRIMARY KEY,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        done = {r[0] for r in conn.execute("SELECT name FROM public.schema_migrations")}

        for path in sorted((db_dir / "migrations").glob("*.sql")):
            if path.name in done:
                continue
            log.info("applying %s", path.name)
            with conn.transaction():
                conn.execute(path.read_text())
                conn.execute("INSERT INTO public.schema_migrations (name) VALUES (%s)", [path.name])
            applied_now.append(path.name)

        for role, password in (("copilot_app", settings.app_db_password),
                               ("mock_systems", settings.mock_db_password)):
            conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)))

        if conn.execute("SELECT to_regclass('public.procrastinate_jobs')").fetchone()[0] is None:
            log.info("applying procrastinate schema")
            with conn.transaction():
                conn.execute(SchemaManager.get_schema())

        # LangGraph checkpoint tables (idempotent; the library tracks its own migrations).
        asyncio.run(_setup_checkpointer(conninfo or settings.owner_database_url))

        with conn.transaction():
            conn.execute((db_dir / "grants.sql").read_text())
    return applied_now


async def _setup_checkpointer(conninfo: str) -> None:
    async with AsyncPostgresSaver.from_conn_string(conninfo) as saver:
        await saver.setup()
