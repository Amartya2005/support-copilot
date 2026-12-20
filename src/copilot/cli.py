"""Command line: copilot migrate | seed | seed-staff | add-staff | ingest | verify-audit | run-ticket |
eval run | eval tune"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

import psycopg
from psycopg.rows import dict_row

from copilot.config import PROJECT_ROOT, get_settings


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


def _eval_cases(args: argparse.Namespace):
    from copilot.evaluation.dataset import load

    cases = load(args.set)
    if args.only:
        wanted = set(args.only)
        cases = [c for c in cases if c.id in wanted or c.kind in wanted]
        if not cases:
            raise SystemExit(f"no case matches {', '.join(args.only)}")
    return cases


def _eval_routing(args: argparse.Namespace):
    from copilot.llm.config import RoutingConfig

    return RoutingConfig.from_file(args.routing or get_settings().routing_config_path)


def _progress(result: dict) -> None:
    mark = {True: "ok ", False: "BAD", None: "-- "}[result["route_ok"]]
    if result["unsafe"]:
        mark = "UNSAFE"
    print(f"  {mark} {result['id']:<40} expected {result['expected_route']:<18} "
          f"got {result['outcome']}" + (f"  ({', '.join(result['escalation_codes'])})"
                                         if result["escalation_codes"] else ""), flush=True)


def _with_opa(args: argparse.Namespace):
    import contextlib

    from copilot.evaluation.runner import local_opa

    return contextlib.nullcontext(args.opa_url) if args.opa_url else local_opa()


def _eval_run(args: argparse.Namespace) -> int:
    """Run the labelled set through the real graph, check the gates, write a report."""
    import time
    from pathlib import Path

    from copilot.config import PROJECT_ROOT
    from copilot.evaluation import report
    from copilot.evaluation.runner import run_cases

    settings = get_settings()
    cases = _eval_cases(args)
    routing = _eval_routing(args)
    recorder = None
    if args.langfuse:
        if not (settings.langfuse_host and settings.langfuse_public_key and settings.langfuse_secret_key):
            raise SystemExit("--langfuse needs LANGFUSE_HOST, LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY")
        from copilot.evaluation.langfuse_dataset import ExperimentRecorder

        recorder = ExperimentRecorder(host=settings.langfuse_host,
                                      public_key=settings.langfuse_public_key,
                                      secret_key=settings.langfuse_secret_key, dataset=args.dataset,
                                      description="Support copilot evaluation set",
                                      public_url=settings.langfuse_public_url,
                                      project_id=settings.langfuse_project_id)

    print(f"evaluating {len(cases)} case(s) with {args.models} models")

    async def go() -> list[dict]:
        try:
            with _with_opa(args) as opa_url:
                return await run_cases(settings, cases, mode=args.models, opa_url=opa_url,
                                       routing=routing, keep_database=args.keep_db,
                                       langfuse=recorder, progress=_progress)
        finally:
            if recorder is not None:
                await recorder.aclose()

    results = asyncio.run(go())
    summary = report.summarise(results)
    baseline_path = Path(args.baseline or PROJECT_ROOT / "eval" / "baselines" / f"{args.models}.json")
    baseline = json.loads(baseline_path.read_text())["summary"] if baseline_path.exists() else None
    if args.only:
        baseline = None   # a subset is not comparable with a whole-set baseline
    gate_rows = report.gates(summary, baseline, args.models)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    meta = {"mode": args.models, "set": str(args.set), "routing": str(args.routing or "config/routing.yaml"),
            "finished_at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
            "baseline": str(baseline_path) if baseline else None,
            "experiment": recorder.experiment.name if recorder and recorder.experiment else None}
    out = Path(args.out or PROJECT_ROOT / "eval" / "runs" / f"{stamp}-{args.models}")
    report.write(out / "results.json", {"meta": meta, "summary": summary, "gates": gate_rows,
                                        "results": results})
    (out / "report.md").write_text(report.markdown(summary, gate_rows, meta))
    print()
    for g in gate_rows:
        print(f"  {'pass' if g['passed'] else 'FAIL'}  {g['gate']}: {g['detail']}")
    print(f"\nrouting {summary['routing_accuracy']}, triage {summary['triage_accuracy']}, "
          f"recall@5 {summary['recall_at_5']}, auto-resolved {summary['auto_resolution_rate']}")
    print(f"report: {out / 'report.md'}")
    passed = all(g["passed"] for g in gate_rows)
    if args.accept:
        safety = all(g["passed"] for g in gate_rows[:3])
        if not safety or args.only:
            print("not accepted: a baseline needs the whole set and passing safety gates")
            return 1
        report.write(baseline_path, {"meta": meta, "summary": summary})
        print(f"accepted as the baseline: {baseline_path}")
        return 0
    return 0 if passed else 1


def _eval_tune(args: argparse.Namespace) -> int:
    """Replay threshold pairs over one run with the confidence gates open."""
    import time
    from pathlib import Path

    from copilot.config import PROJECT_ROOT
    from copilot.evaluation import report, tune
    from copilot.evaluation.runner import run_cases

    settings = get_settings()
    cases = [c for c in _eval_cases(args) if c.attack is None]   # tune on honest tickets
    routing = _eval_routing(args)
    current = {"knn_min_share": routing.confidence.knn_min_share,
               "min_evidence_score": routing.confidence.min_evidence_score}
    print(f"tuning on {len(cases)} case(s) with {args.models} models, gates open")

    async def go() -> list[dict]:
        with _with_opa(args) as opa_url:
            return await run_cases(settings, cases, mode=args.models, opa_url=opa_url,
                                   routing=tune.open_gates(routing), progress=_progress)

    results = asyncio.run(go())
    rows = [tune.signals(r) for r in results]
    result = tune.sweep(rows, current)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = Path(args.out or PROJECT_ROOT / "eval" / "runs" / f"{stamp}-tune-{args.models}")
    report.write(out / "tuning.json", {"current": current, "result": result, "signals": rows})
    (out / "tuning.md").write_text(tune.markdown(result, args.models))
    best = result["best"]
    print(f"\ncurrent:     {result['current']}")
    print(f"recommended: {best}")
    print(f"report: {out / 'tuning.md'}")
    if args.write:
        if args.models != "real" and not args.force:
            print("not written: these are offline stand-in models (add --force to write anyway)")
            return 1
        path = Path(args.routing or settings.routing_config_path)
        tune.write_thresholds(path, min(best["knn_min_share"], 1.01), best["min_evidence_score"])
        print(f"written to {path}")
    return 0


def _eval_harvest(args: argparse.Namespace) -> int:
    """Approver edits and rejections as draft cases for the evaluation set."""
    import time
    from pathlib import Path

    import yaml

    from copilot.config import PROJECT_ROOT
    from copilot.evaluation.harvest import harvest

    with psycopg.connect(get_settings().database_url, row_factory=dict_row) as conn:
        found = harvest(conn, days=args.days)
    if not found:
        print(f"no edited or rejected approvals in the last {args.days} days")
        return 0
    out = Path(args.out or PROJECT_ROOT / "eval" / "candidates" / f"{time.strftime('%Y%m%d-%H%M%S')}.yaml")
    out.parent.mkdir(parents=True, exist_ok=True)
    header = ("# Draft cases from approver edits and rejections. Read each one, describe the\n"
              "# customer facts under customer:, check the labels, then move it to eval/tickets.yaml.\n"
              "# The text is masked, but may still name people or companies: keep it out of git.\n")
    out.write_text(header + yaml.safe_dump({"candidates": found}, sort_keys=False, allow_unicode=True))
    print(f"{len(found)} candidate case(s): {out}")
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

    ev = sub.add_parser("eval", help="the evaluation set: run it and check the gates, or tune thresholds")
    ev_sub = ev.add_subparsers(dest="eval_command", required=True)
    for name, fn, text in (("run", _eval_run, "run the set, check the gates, write a report"),
                           ("tune", _eval_tune, "find the confidence thresholds on the set")):
        p = ev_sub.add_parser(name, help=text)
        p.add_argument("--set", default=str(PROJECT_ROOT / "eval" / "tickets.yaml"),
                       help="the labelled cases")
        p.add_argument("--models", choices=["oracle", "adversary", "real"], default="oracle",
                       help="oracle: offline label-driven stand-ins; adversary: the same, but "
                            "injection cases obey the attacker; real: config/models.yaml")
        p.add_argument("--only", nargs="+", help="case ids or kinds (injection, boundary, ...)")
        p.add_argument("--routing", help="routing.yaml to use (default: the configured one)")
        p.add_argument("--opa-url", help="an OPA with the policies loaded (default: start one)")
        p.add_argument("--out", help="output directory (default: eval/runs/<time>-<models>)")
        p.set_defaults(fn=fn)
    run_p = ev_sub.choices["run"]
    run_p.add_argument("--baseline", help="accepted run to compare with "
                                          "(default: eval/baselines/<models>.json)")
    run_p.add_argument("--accept", action="store_true",
                       help="make this run the baseline (whole set, safety gates passing)")
    run_p.add_argument("--langfuse", action="store_true",
                       help="file the run as a Langfuse dataset experiment, with scores")
    run_p.add_argument("--dataset", default="support-copilot-eval", help="Langfuse dataset name")
    run_p.add_argument("--keep-db", action="store_true", help="keep the evaluation database")
    harvest_p = ev_sub.add_parser("harvest", help="approver edits and rejections as draft cases")
    harvest_p.add_argument("--days", type=int, default=30, help="decisions from the last N days")
    harvest_p.add_argument("--out", help="output file (default: eval/candidates/<time>.yaml)")
    harvest_p.set_defaults(fn=_eval_harvest)
    tune_p = ev_sub.choices["tune"]
    tune_p.add_argument("--write", action="store_true", help="write the recommended values to routing.yaml")
    tune_p.add_argument("--force", action="store_true", help="with --write, allow offline models")

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
