#!/usr/bin/env python3
"""Remove one seeded batch from a test environment.

Two phases, in this order:

  1. soft delete every object of the batch through the normal business DELETE
     endpoint, children before parents, so referential rules stay satisfied;
  2. hard purge the remaining soft-deleted rows through the test-only
     /api/v1/_test/cleanup endpoint.

The hard purge only exists in a test environment, and that is one reason the
production guard (E2E_ENV=prod) is mandatory before any request is sent.

Usage:
    python e2e/tools/cleanup.py --run-id seed-baseline-53b6692b
    python e2e/tools/cleanup.py --scenario baseline --dry-run

Exit codes:
    0  the batch is gone (or a dry run found it)
    1  something is left over or a delete failed
    2  configuration / argument error (nothing was sent)
    3  the target looks like production (nothing was sent)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):  # allow "python e2e/tools/cleanup.py"
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from e2e.lib.cleanup_runner import CleanupRunner, render_cleanup_report
from e2e.lib.config import (
    EXIT_CONFIG,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_UNSAFE,
    ConfigError,
    UnsafeTarget,
    load_config,
)
from e2e.lib.http_client import HttpClient, HttpError
from e2e.lib.plan import PlanError, build_plan
from e2e.lib.report import Console
from e2e.lib.scenario import ScenarioError, available_scenarios, load_scenario

DESCRIPTION = "Delete one seeded batch: business soft delete first, then test-only hard purge."


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cleanup.py",
        description=DESCRIPTION,
        epilog=(
            "scenarios: %s\n"
            "exit codes: 0 cleaned, 1 leftovers, 2 config, 3 unsafe target"
            % ", ".join(available_scenarios())
        ),
    )
    parser.add_argument("--run-id", help="batch id to remove (see seed.py output)")
    parser.add_argument(
        "--scenario",
        help="derive the batch id from a scenario instead of passing --run-id",
    )
    parser.add_argument("--api-base", help="API base URL (default: $E2E_API_BASE)")
    parser.add_argument("--token", help="bearer token (default: $E2E_API_TOKEN)")
    parser.add_argument("--dry-run", action="store_true", help="report the batch, delete nothing")
    parser.add_argument("--timeout", type=float, help="per-request timeout in seconds")
    parser.add_argument("--retries", type=int, help="retries for 429/5xx responses")
    parser.add_argument(
        "--allow-env",
        metavar="NAME",
        help="treat E2E_ENV as NAME instead of failing on an unknown value",
    )
    parser.add_argument("--report", metavar="PATH", help="also write the JSON outcome to PATH")
    parser.add_argument("--json", action="store_true", help="print JSON instead of tables")
    parser.add_argument("--quiet", "-q", action="store_true", help="only warnings and errors")
    parser.add_argument("--verbose", "-v", action="store_true", help="per-object progress")
    return parser


def _resolve_run_id(args, console: Console) -> str | None:
    if args.run_id and args.scenario:
        console.error("pass either --run-id or --scenario, not both")
        return None
    if args.scenario:
        try:
            plan = build_plan(load_scenario(args.scenario))
        except (ScenarioError, PlanError) as exc:
            console.error(str(exc))
            return None
        return plan.run_id
    if args.run_id:
        return args.run_id.strip()
    console.error("--run-id is required (or --scenario to derive it)")
    return None


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    console = Console(quiet=args.quiet, verbose=args.verbose)

    run_id = _resolve_run_id(args, console)
    if not run_id:
        return EXIT_CONFIG

    # production guard first: no client exists until the target is known safe
    try:
        config = load_config(
            api_base=args.api_base,
            token=args.token,
            environment=None,
            allow_env=args.allow_env,
            timeout=args.timeout,
            retries=args.retries,
        )
    except UnsafeTarget as exc:
        console.error(str(exc))
        return EXIT_UNSAFE
    except ConfigError as exc:
        console.error(str(exc))
        return EXIT_CONFIG

    console.info("batch     : %s" % run_id)
    console.info("target    : %s (env=%s)" % (config.display_base, config.environment))
    if args.dry_run:
        console.info("mode      : dry-run (nothing is deleted)")
    if config.warning:
        console.warn(config.warning)

    client = HttpClient(
        api_base=config.api_base,
        token=config.token,
        timeout=config.timeout,
        retries=config.retries,
        display_base=config.display_base,
        logger=console.detail,
    )
    runner = CleanupRunner(
        run_id=run_id,
        client=client,
        dry_run=args.dry_run,
        verbose=args.verbose,
    )
    try:
        outcome = runner.run()
    except HttpError as exc:
        console.error("request failed: %s" % exc)
        return EXIT_FAILED
    except RuntimeError as exc:
        console.error(str(exc))
        return EXIT_FAILED
    finally:
        client.close()

    payload = outcome.as_dict()
    payload["target"] = config.display_base
    payload["environment"] = config.environment
    payload["requests_sent"] = client.requests_sent
    payload["write_attempts"] = client.write_attempts

    if args.json:
        console.json(payload)
    else:
        console.block("")
        console.block(render_cleanup_report(outcome))
        console.block("")
        rows = [
            (kind, before, outcome.overall_after.get(kind, 0))
            for kind, before in sorted(outcome.overall_before.items())
        ]
        if rows:
            from e2e.lib.report import table

            console.block("live totals, all batches (before -> after)")
            console.block(table(["object", "before", "after"], rows))
    if args.report:
        _write_report(Path(args.report), payload, console)

    if not outcome.ok:
        for error in outcome.errors[:20]:
            console.error(error)
        console.error(
            "batch %s still has %d objects" % (run_id, outcome.remaining_total)
        )
        return EXIT_FAILED
    if outcome.dry_run:
        console.info(
            "result: PASS dry-run (would delete %d objects of batch %s) in %.1fs"
            % (outcome.found_total, run_id, outcome.elapsed)
        )
        return EXIT_OK
    console.info(
        "result: PASS (found=%d soft-deleted=%d purged=%d remaining=0) in %.1fs"
        % (
            outcome.found_total,
            outcome.soft_deleted_total,
            outcome.purged_total,
            outcome.elapsed,
        )
    )
    return EXIT_OK


def _write_report(path: Path, payload: dict, console: Console) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        console.detail("report written to %s" % path)
    except OSError as exc:
        console.warn("cannot write report %s: %s" % (path, exc))


if __name__ == "__main__":
    sys.exit(main())
