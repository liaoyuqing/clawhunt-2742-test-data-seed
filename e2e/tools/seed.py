#!/usr/bin/env python3
"""Seed one E2E scenario into a test environment through the business APIs.

The script is idempotent by construction: every record has a deterministic
external_key, so a second run finds the first run's rows and only counts them
as "skipped". Nothing is ever updated or deleted here.

Usage:
    python e2e/tools/seed.py --scenario baseline
    python e2e/tools/seed.py --scenario loop1 --dry-run
    python e2e/tools/seed.py --scenario baseline --json --report docs/evidence/seed.json

Exit codes:
    0  every record exists and every cardinality check passed
    1  at least one write or verification failed
    2  configuration or scenario error (nothing was sent)
    3  the target looks like production (nothing was sent)
    4  a prerequisite scenario has not been seeded yet (nothing was written)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):  # allow "python e2e/tools/seed.py" without installation
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from e2e.lib.config import (
    EXIT_CONFIG,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_PREREQ,
    EXIT_UNSAFE,
    ConfigError,
    UnsafeTarget,
    load_config,
)
from e2e.lib.http_client import HttpClient, HttpError
from e2e.lib.plan import PlanError, build_plan
from e2e.lib.report import Console, table
from e2e.lib.scenario import ScenarioError, available_scenarios, load_scenario
from e2e.lib.seed_runner import (
    PrerequisiteError,
    SeedRunner,
    batch_prefix,
    render_seed_report,
)

DESCRIPTION = "Seed one E2E test-data scenario through the business APIs (idempotent)."


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="seed.py",
        description=DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "scenarios: %s\n"
            "exit codes: 0 ok, 1 failed, 2 config, 3 unsafe target, 4 missing prerequisite"
            % ", ".join(available_scenarios())
        ),
    )
    parser.add_argument("--scenario", "-s", help="scenario to seed, e.g. baseline")
    parser.add_argument("--list", action="store_true", help="list bundled scenarios and exit")
    parser.add_argument("--api-base", help="API base URL (default: $E2E_API_BASE)")
    parser.add_argument("--token", help="bearer token (default: $E2E_API_TOKEN)")
    parser.add_argument(
        "--run-id",
        help="override the derived batch id (default: seed-<scenario>-<plan digest>)",
    )
    parser.add_argument("--dry-run", action="store_true", help="read-only: report what would change")
    parser.add_argument("--no-verify", action="store_true", help="skip the cardinality checks")
    parser.add_argument(
        "--strict-business",
        action="store_true",
        help="fail instead of using the management fallback for activation",
    )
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
    parser.add_argument("--verbose", "-v", action="store_true", help="per-collection progress")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    console = Console(quiet=args.quiet, verbose=args.verbose)

    if args.list:
        for name in available_scenarios():
            scenario = load_scenario(name)
            print("%-10s %s" % (name, scenario.title))
        return EXIT_OK
    if not args.scenario:
        parser.error("--scenario is required (or use --list)")

    # 1. scenario and plan are pure functions of the YAML: validate before any I/O.
    try:
        scenario = load_scenario(args.scenario)
        plan = build_plan(scenario)
    except (ScenarioError, PlanError) as exc:
        console.error(str(exc))
        return EXIT_CONFIG
    problems = plan.expect_mismatches()
    if problems:
        console.error(
            "scenario %r contradicts its own expect block:" % scenario.name
        )
        for problem in problems:
            console.error("  - " + problem)
        return EXIT_CONFIG

    # 2. the production guard runs before the client exists, so nothing is sent.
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

    console.info("scenario  : %s - %s" % (scenario.name, scenario.title))
    console.info("target    : %s (env=%s)" % (config.display_base, config.environment))
    console.info("batch     : %s" % (args.run_id or plan.run_id))
    console.info(
        "plan      : %d records in %d collections"
        % (plan.record_count, len(plan.collections))
    )
    if args.dry_run:
        console.info("mode      : dry-run (no writes)")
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
    runner = SeedRunner(
        plan=plan,
        client=client,
        run_id=args.run_id,
        dry_run=args.dry_run,
        verify=not args.no_verify,
        strict_business=args.strict_business,
        verbose=args.verbose,
        prefix=batch_prefix(plan, args.run_id),
    )
    try:
        outcome = runner.run()
    except PrerequisiteError as exc:
        console.error(str(exc))
        return EXIT_PREREQ
    except ConfigError as exc:
        console.error(str(exc))
        return EXIT_CONFIG
    except HttpError as exc:
        console.error("request failed: %s" % exc)
        return EXIT_FAILED
    finally:
        client.close()

    payload = outcome.as_dict()
    payload["scenario"] = scenario.name
    payload["target"] = config.display_base
    payload["environment"] = config.environment
    payload["requests_sent"] = client.requests_sent
    payload["write_attempts"] = client.write_attempts

    if args.json:
        console.json(payload)
    else:
        _print_human(console, plan, outcome, runner.prefix)
    if args.report:
        _write_report(Path(args.report), payload, console)

    if not outcome.ok:
        for error in outcome.errors[:20]:
            console.error(error)
        if len(outcome.errors) > 20:
            console.error("... and %d more errors" % (len(outcome.errors) - 20))
        console.info(
            "result: FAIL (created=%d skipped=%d failed=%d)"
            % (outcome.created, outcome.skipped, outcome.failed)
        )
        return EXIT_FAILED
    console.info(
        "result: PASS (created=%d skipped=%d failed=%d) in %.1fs"
        % (outcome.created, outcome.skipped, outcome.failed, outcome.elapsed)
    )
    return EXIT_OK


def _print_human(console: Console, plan, outcome, prefix: str) -> None:
    if outcome.imports:
        console.info("imports   : " + ", ".join(
            "%s=%d" % (name, count) for name, count in sorted(outcome.imports.items())
        ))
    console.block("")
    console.block(render_seed_report(outcome, [part.kind for part in plan.collections]))
    if outcome.actions:
        console.block("")
        console.block("actions")
        rows = [
            (
                action["id"],
                action["collection"],
                action["via"],
                action["calls"],
                action["failures"],
                action["status"],
            )
            for action in outcome.actions
        ]
        console.block(table(["action", "collection", "via", "calls", "failed", "status"], rows))
    if outcome.verify:
        console.block("")
        console.block("verify (business list APIs, external_key_prefix=%s)" % prefix)
        rows = [
            (row.kind, row.expected, row.actual, "PASS" if row.ok else "FAIL")
            for row in outcome.verify
        ]
        console.block(table(["object", "expected", "actual", "result"], rows))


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
