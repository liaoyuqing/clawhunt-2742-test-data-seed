"""Zero-dependency loader for the YAML subset used by e2e/scenarios/*.yaml.

The scenario files deliberately stay inside a small, fully documented subset so
the toolchain runs on a bare Python 3.11 install (standard library only, no
site-packages, no network):

  * block mappings and block sequences, nested purely by indentation
  * plain, single-quoted and double-quoted scalars
  * integers, floats, true / false, null / ~
  * inline flow sequences of scalars: [baseline, loop1]
  * comments introduced by '#' at line start or after whitespace

Anything outside that subset (block scalars with '|' or '>', anchors, aliases,
tags, flow mappings) raises YamlError instead of being silently mis-parsed, so
a scenario file that drifts out of the subset fails loudly during loading.
scripts/crosscheck_yaml.py re-reads every scenario with PyYAML when it happens
to be installed, to prove the files really are valid YAML.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

__all__ = ["YamlError", "load", "load_file"]


class YamlError(ValueError):
    """Raised when a document uses syntax outside the supported subset."""


_INT_RE = re.compile(r"-?\d+\Z")
_FLOAT_RE = re.compile(r"-?\d+\.\d+\Z")
_UNSUPPORTED_START = {
    "|": "block scalar with a literal indicator (|) is not supported",
    ">": "block scalar with a folded indicator (>) is not supported",
    "&": "anchors (&name) are not supported",
    "*": "aliases (*name) are not supported",
    "!": "tags (!tag) are not supported",
    "{": "flow mappings ({...}) are not supported; use block style",
}


def load_file(path: str | Path) -> Any:
    """Load one YAML document from *path* (UTF-8, BOM tolerated)."""
    text = Path(path).read_text(encoding="utf-8-sig")
    return load(text, source=str(path))


def load(text: str, source: str = "<string>") -> Any:
    """Parse one YAML document from *text*."""
    lines = _tokenize(text, source)
    if not lines:
        return None
    value, index = _parse_block(lines, 0, lines[0][0], source)
    if index != len(lines):
        indent, body, number = lines[index]
        raise YamlError(
            f"{source}:{number}: unexpected indentation (indent {indent}) for {body!r}"
        )
    return value


def _tokenize(text: str, source: str) -> list[tuple[int, str, int]]:
    lines: list[tuple[int, str, int]] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        if raw.startswith("\ufeff"):
            raw = raw[1:]
        leading = raw[: len(raw) - len(raw.lstrip())]
        if "\t" in leading:
            raise YamlError(f"{source}:{number}: tabs are not allowed for indentation")
        stripped = _strip_comment(raw).rstrip()
        if not stripped.strip():
            continue
        if stripped.strip() in ("---", "..."):
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        lines.append((indent, stripped.strip(), number))
    return lines


def _strip_comment(line: str) -> str:
    quote: str | None = None
    out: list[str] = []
    for position, char in enumerate(line):
        if quote:
            if char == quote and line[position - 1 : position] != "\\":
                quote = None
            out.append(char)
            continue
        if char in "\"'":
            quote = char
            out.append(char)
            continue
        if char == "#" and (position == 0 or line[position - 1] in " \t"):
            break
        out.append(char)
    return "".join(out)


def _parse_block(
    lines: list[tuple[int, str, int]], index: int, indent: int, source: str
) -> tuple[Any, int]:
    if index >= len(lines):
        return None, index
    if lines[index][1].startswith("- ") or lines[index][1] == "-":
        return _parse_sequence(lines, index, indent, source)
    return _parse_mapping(lines, index, indent, source)


def _parse_sequence(
    lines: list[tuple[int, str, int]], index: int, indent: int, source: str
) -> tuple[list[Any], int]:
    items: list[Any] = []
    total = len(lines)
    while index < total:
        line_indent, body, number = lines[index]
        if line_indent < indent:
            break
        if line_indent > indent:
            raise YamlError(f"{source}:{number}: unexpected indentation in sequence")
        if not (body.startswith("- ") or body == "-"):
            break
        item = body[1:].strip()
        if not item:
            index += 1
            if index < total and lines[index][0] > indent:
                value, index = _parse_block(lines, index, lines[index][0], source)
            else:
                value = None
            items.append(value)
            continue
        if _looks_like_mapping_entry(item):
            block = [(indent + 2, item, number)]
            index += 1
            while index < total and lines[index][0] > indent:
                block.append(lines[index])
                index += 1
            value, consumed = _parse_block(block, 0, indent + 2, source)
            if consumed != len(block):
                raise YamlError(f"{source}:{number}: malformed mapping inside sequence")
            items.append(value)
            continue
        items.append(_scalar(item, number, source))
        index += 1
    return items, index


def _parse_mapping(
    lines: list[tuple[int, str, int]], index: int, indent: int, source: str
) -> tuple[dict[str, Any], int]:
    mapping: dict[str, Any] = {}
    total = len(lines)
    while index < total:
        line_indent, body, number = lines[index]
        if line_indent < indent:
            break
        if line_indent > indent:
            raise YamlError(f"{source}:{number}: unexpected indentation in mapping")
        if body.startswith("- "):
            break
        key, remainder = _split_key(body, number, source)
        index += 1
        if remainder:
            mapping[key] = _scalar(remainder, number, source)
        elif index < total and lines[index][0] > indent:
            value, index = _parse_block(lines, index, lines[index][0], source)
            mapping[key] = value
        else:
            mapping[key] = None
    return mapping, index


def _looks_like_mapping_entry(item: str) -> bool:
    if item[:1] in ("\"", "'", "[", "{"):
        return False
    try:
        _split_key(item, 0, "<inline>")
    except YamlError:
        return False
    return True


def _split_key(body: str, number: int, source: str) -> tuple[str, str]:
    quote: str | None = None
    for position, char in enumerate(body):
        if quote:
            if char == quote and body[position - 1 : position] != "\\":
                quote = None
            continue
        if char in "\"'":
            quote = char
            continue
        if char == ":" and (position + 1 == len(body) or body[position + 1] == " "):
            key = body[:position].strip()
            if not key:
                raise YamlError(f"{source}:{number}: empty mapping key")
            return key, body[position + 1 :].strip()
    raise YamlError(f"{source}:{number}: expected 'key: value', got {body!r}")


def _scalar(text: str, number: int, source: str) -> Any:
    token = text.strip()
    if not token:
        return None
    if token[0] in _UNSUPPORTED_START:
        raise YamlError(f"{source}:{number}: {_UNSUPPORTED_START[token[0]]}")
    if token[0] == '"':
        if not token.endswith('"') or len(token) < 2:
            raise YamlError(f"{source}:{number}: unterminated double-quoted scalar")
        return _unescape(token[1:-1], number, source)
    if token[0] == "'":
        if not token.endswith("'") or len(token) < 2:
            raise YamlError(f"{source}:{number}: unterminated single-quoted scalar")
        return token[1:-1].replace("''", "'")
    if token in ("null", "Null", "NULL", "~"):
        return None
    if token in ("true", "True", "TRUE"):
        return True
    if token in ("false", "False", "FALSE"):
        return False
    if _INT_RE.match(token):
        return int(token)
    if _FLOAT_RE.match(token):
        return float(token)
    if token.startswith("[") and token.endswith("]"):
        inner = token[1:-1].strip()
        if not inner:
            return []
        return [_scalar(part, number, source) for part in _split_flow(inner)]
    return token


def _split_flow(text: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    quote: str | None = None
    for char in text:
        if quote:
            current.append(char)
            if char == quote:
                quote = None
            continue
        if char in "\"'":
            quote = char
            current.append(char)
            continue
        if char == ",":
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts


def _unescape(text: str, number: int, source: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        index += 1
        if index >= len(text):
            raise YamlError(f"{source}:{number}: dangling escape in quoted scalar")
        escape = text[index]
        mapping = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "/": "/", "0": "\0"}
        if escape not in mapping:
            raise YamlError(f"{source}:{number}: unsupported escape backslash-{escape}")
        out.append(mapping[escape])
        index += 1
    return "".join(out)
