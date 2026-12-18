"""Command line: copilot migrate | seed | verify-audit"""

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


def _verify_audit(_: argparse.Namespace) -> int:
    from copilot.audit import verify_all_chains

    async def run() -> dict:
        async with await psycopg.AsyncConnection.connect(
            get_settings().database_url, row_factory=dict_row
        ) as conn:
            return await verify_all_chains(conn)

    result = asyncio.run(run())
    print(json.dumps(result, indent=2, default=str))
    return 0 if result["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="copilot")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="apply schema migrations and grants").set_defaults(fn=_migrate)

    seed = sub.add_parser("seed", help="replace the simulated systems' data with a fresh world")
    seed.add_argument("--customers", type=int, default=300)
    seed.add_argument("--seed", type=int, default=42)
    seed.set_defaults(fn=_seed)

    sub.add_parser("verify-audit", help="re-walk every audit hash chain").set_defaults(
        fn=_verify_audit)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
