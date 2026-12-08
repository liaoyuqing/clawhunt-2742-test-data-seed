"""Console / JSON reporting helpers shared by seed.py and cleanup.py."""

from __future__ import annotations

import json
from typing import Any, Iterable, Sequence

__all__ = ["table", "format_counts", "Console"]


def table(headers: Sequence[str], rows: Iterable[Sequence[Any]], aligns: str | None = None) -> str:
    """Render a plain ASCII table (no external dependency, stable in logs)."""
    rows = [[_cell(value) for value in row] for row in rows]
    headers = list(headers)
    widths = [len(header) for header in headers]
    for row in rows:
        for position, cell in enumerate(row):
            widths[position] = max(widths[position], len(cell))
    aligns = aligns or ("l" + "r" * (len(headers) - 1))
    lines = ["  ".join(_pad(headers[i], widths[i], "l") for i in range(len(headers)))]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append(
            "  ".join(_pad(row[i], widths[i], aligns[i]) for i in range(len(headers)))
        )
    return "\n".join(lines)


def _cell(value: Any) -> str:
    if value is None:
        return "-"
    return str(value)


def _pad(value: str, width: int, align: str) -> str:
    return value.rjust(width) if align == "r" else value.ljust(width)


def format_counts(mapping: dict[str, int]) -> str:
    if not mapping:
        return "none"
    return ", ".join("%s=%d" % (key, mapping[key]) for key in sorted(mapping))


class Console:
    """Tiny logger: human lines on stdout, warnings/errors on stderr."""

    def __init__(self, quiet: bool = False, verbose: bool = False) -> None:
        self.quiet = quiet
        self.verbose = verbose

    def info(self, message: str) -> None:
        if not self.quiet:
            print(message, flush=True)

    def detail(self, message: str) -> None:
        if self.verbose and not self.quiet:
            print(message, flush=True)

    def warn(self, message: str) -> None:
        print("[warn] " + message, flush=True)

    def error(self, message: str) -> None:
        print("[error] " + message, flush=True)

    def block(self, text: str) -> None:
        if not self.quiet:
            print(text, flush=True)

    def json(self, payload: Any) -> None:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), flush=True)
