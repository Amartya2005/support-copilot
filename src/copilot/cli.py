"""Command line: copilot migrate | seed | seed-staff | add-staff | ingest | verify-audit | run-ticket"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

import psycopg
from psycopg.rows import dict_row

from copilot.config import get_settings


def _migrate(_: argparse.Namespace) -> int:
    from copilot.migrate import run_migrations

    applied = run_migrations(get_settings())
    print(f"applied {len(applied)} migration(s): {', '.join(applied) or 'none'}")
    return 0


def _seed(args: argparse.Namespace) -> int:
    from copilot.seed import seed_database

    result = seed_database(get_settings().owner_database_url, args.customers, args.seed)
    print(f"seeded {result.customers} customers")
    print("background anomalies:", ", ".join(f"{k}={v}" for k, v in result.anomalies.items()))
    print("\nscenario customers (use these emails in the demo):")
    for key, c in result.scenarios.items():
        print(f"  {key:<22} {c['customer_id']:<8} {c['tier']:<11} {c['contacts'][0]}")
    return 0


def _password(args: argparse.Namespace) -> str:
    import getpass
    import os

    password = os.environ.get(args.password_env) if args.password_env else None
    return password or getpass.getpass("Password for the account(s): ")


def _add_staff(args: argparse.Namespace) -> int:
    from copilot.auth import add_staff_sync

    roles = [r.strip() for r in args.roles.split(",") if r.strip()]
    with psycopg.connect(get_settings().owner_database_url, row_factory=dict_row) as conn:
        staff_id = add_staff_sync(conn, email=args.email, name=args.name, roles=roles,
                                  password=_password(args))
    print(f"staff {staff_id}: {args.email} ({', '.join(roles)})")
    return 0


def _seed_staff(args: argparse.Namespace) -> int:
    """Demo approvers, one or more per role, all with the password you give."""
    from copilot.auth import DEMO_STAFF, add_staff_sync

    password = _password(args)
    with psycopg.connect(get_settings().owner_database_url, row_factory=dict_row) as conn:
        for email, name, roles in DEMO_STAFF:
            add_staff_sync(conn, email=email, name=name, roles=roles, password=password)
            print(f"  {email:<34} {', '.join(roles)}")
    return 0


def _verify_audit(_: argparse.Namespace) -> int:
    from copilot.audit import verify_all_chains

    async def run() -> dict:
        async with await psycopg.AsyncConnection.connect(
            get_settings().database_url, row_factory=dict_row
        ) as conn:
            from copilot.actions.executor import unauthorised_actions

            result = await verify_all_chains(conn)
            result["unauthorised_actions"] = await unauthorised_actions(conn)
            result["ok"] = result["ok"] and not result["unauthorised_actions"]
            return result

    result = asyncio.run(run())
    print(json.dumps(result, indent=2, default=str))
    return 0 if result["ok"] else 1


def _ingest(args: argparse.Namespace) -> int:
    """Index the help center and the labelled triage examples (embeddings via the model server)."""
    import httpx

    from copilot.graph.deps import model_clients
    from copilot.kb.ingest import ingest_knowledge, ingest_triage_examples
    from copilot.llm.config import ModelsConfig

    settings = get_settings()

    async def run() -> dict:
        async with httpx.AsyncClient() as http:
            models = ModelsConfig.from_file(settings.models_config_path)
            _, embedder, _ = model_clients(settings, models, http)
            async with await psycopg.AsyncConnection.connect(
                settings.database_url, row_factory=dict_row
            ) as conn:
                kb = await ingest_knowledge(conn, embedder, settings.knowledge_dir, force=args.force)
                examples = await ingest_triage_examples(conn, embedder, settings.triage_examples_path)
                return {"knowledge": kb, "triage_examples": examples}

    print(json.dumps(asyncio.run(run()), indent=2))
    return 0


def _run_ticket(args: argparse.Namespace) -> int:
    """Run the case graph for one ticket in this process (no worker), for debugging."""
    from copilot.worker.tasks import get_runner

    async def run() -> dict:
        runner = await get_runner()
        try:
            return await runner.run(args.ticket_id)
        finally:
            await runner.deps.aclose()

    print(json.dumps(asyncio.run(run()), indent=2, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="copilot")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="apply schema migrations and grants").set_defaults(fn=_migrate)

    seed = sub.add_parser("seed", help="replace the simulated systems' data with a fresh world")
    seed.add_argument("--customers", type=int, default=300)
    seed.add_argument("--seed", type=int, default=42)
    seed.set_defaults(fn=_seed)

    add_staff = sub.add_parser("add-staff", help="create or update a staff account")
    add_staff.add_argument("--email", required=True)
    add_staff.add_argument("--name", required=True)
    add_staff.add_argument("--roles", required=True, help="comma-separated, e.g. agent,billing_approver")
    add_staff.add_argument("--password-env", help="read the password from this environment variable "
                                                  "(default: prompt)")
    add_staff.set_defaults(fn=_add_staff)

    seed_staff = sub.add_parser("seed-staff", help="create the demo staff accounts (one per role)")
    seed_staff.add_argument("--password-env", help="read the password from this environment variable "
                                                   "(default: prompt)")
    seed_staff.set_defaults(fn=_seed_staff)

    ingest = sub.add_parser("ingest", help="index knowledge/ and the triage examples")
    ingest.add_argument("--force", action="store_true", help="re-embed every document")
    ingest.set_defaults(fn=_ingest)

    run_ticket = sub.add_parser("run-ticket", help="run the case graph for one ticket, in process")
    run_ticket.add_argument("ticket_id", type=int)
    run_ticket.set_defaults(fn=_run_ticket)

    sub.add_parser(
        "verify-audit", help="re-walk every audit hash chain and check every action was authorised"
    ).set_defaults(fn=_verify_audit)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
