"""Cross-check the bundled YAML reader against PyYAML and the built plans.

The tooling ships a small dependency-free YAML subset reader so that the seed
and cleanup commands run on a bare Python 3.11 install. This script proves the
subset reader agrees with a real YAML parser whenever PyYAML is available, and
that every scenario builds a plan whose record totals match its `expect` block.

Usage:  python scripts/crosscheck.py [--strict]

--strict turns a missing PyYAML install into a failure; without it the script
reports the cross-check as skipped and still validates the plans.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from e2e.lib.plan import build_plan  # noqa: E402
from e2e.lib.scenario import load_scenario, scenario_path  # noqa: E402
from e2e.lib.yamlload import load_file  # noqa: E402


def _pyyaml() -> object | None:
    try:
        import yaml  # type: ignore
    except Exception:
        return None
    return yaml


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="crosscheck.py")
    parser.add_argument("--strict", action="store_true", help="fail when PyYAML is missing")
    args = parser.parse_args(argv)

    yaml = _pyyaml()
    failures = 0
    rows = []
    for name in ("baseline", "loop1", "loop2", "loop3", "loop4", "sales"):
        path = scenario_path(name)
        mine = load_file(path)
        plan = build_plan(load_scenario(name))
        mismatches = plan.expect_mismatches()
        parses = "n/a"
        if yaml is not None:
            theirs = yaml.safe_load(path.read_text(encoding="utf-8"))
            parses = "equal" if theirs == mine else "DIFFERENT"
            if theirs != mine:
                failures += 1
        if mismatches:
            failures += 1
        rows.append(
            (
                name,
                plan.record_count,
                len(plan.collections),
                parses,
                "ok" if not mismatches else "; ".join(mismatches),
            )
        )
    if yaml is None and args.strict:
        print("PyYAML is not installed and --strict was given", file=sys.stderr)
        return 2

    width = max(len(row[0]) for row in rows) + 2
    print("scenario".ljust(width) + "records  collections  yaml-crosscheck  expect")
    for name, records, collections, parses, expect in rows:
        print(
            name.ljust(width)
            + str(records).rjust(7)
            + str(collections).rjust(13)
            + parses.rjust(17)
            + "  "
            + expect
        )
    if yaml is None:
        print("note: PyYAML is not installed, the parser cross-check was skipped")
    print("result: %s" % ("PASS" if failures == 0 else "FAIL (%d)" % failures))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
