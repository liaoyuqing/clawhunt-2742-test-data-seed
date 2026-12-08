"""Plan builder: scenario YAML -> deterministic list of records.

Determinism matters twice: the same scenario must produce byte-identical
payloads and external keys on every run (so seeding is idempotent), and the
run id is derived from that plan digest (so cleanup can find exactly the batch
a seed run created without bookkeeping files).

Template syntax used inside "fields" and "external_key":

  {index}            local index, 1-based (per parent when per_parent is set)
  {index:04d}        same, zero padded
  {gindex}           global index inside the collection
  {parent_index}     index of the parent record (1-based)
  {parent_count}     number of parent records
  {parent_code}      value of the parent record field "code"
  {scenario}         scenario name
  {cycle:pool}       pool value picked by local index: pool[(index - 1) % len]
  {parent_cycle:pool} same, but keyed by parent index
  =expression        arithmetic/boolean expression over index, parent_index,
                     gindex, parent_count and count, e.g. "=(index - 1) % 3 + 1"

Everything is evaluated with the standard library only; the expression
evaluator whitelists a handful of AST nodes instead of calling eval().
"""

from __future__ import annotations

import ast
import hashlib
import json
import operator
import re
from dataclasses import dataclass
from typing import Any

from .endpoints import KIND_PATHS
from .scenario import Collection, Scenario

__all__ = [
    "PlanError",
    "PlannedRecord",
    "CollectionPlan",
    "Plan",
    "build_plan",
    "eval_expr",
    "render_template",
    "run_id_for",
]

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_CMP_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}
_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$")

_TOKEN = re.compile(
    r"\{(cycle|parent_cycle):([a-z0-9_]+)\}"
    r"|\{([a-z_]+)(?::(\d+)d)?\}"
)


class PlanError(ValueError):
    """Raised when a template cannot be resolved or the plan is inconsistent."""


@dataclass(frozen=True)
class PlannedRecord:
    collection: str
    kind: str
    index: int
    gindex: int
    parent_index: int | None
    parent_collection: str | None
    external_key: str
    fields: dict[str, Any]
    link_exprs: tuple[tuple[str, str, str], ...] = ()

    def sort_key(self) -> tuple[str, str]:
        return (self.collection, self.external_key)


@dataclass(frozen=True)
class CollectionPlan:
    collection: Collection
    kind: str
    path: str
    records: tuple[PlannedRecord, ...]


@dataclass(frozen=True)
class Plan:
    scenario: Scenario
    collections: tuple[CollectionPlan, ...]
    totals: dict[str, int]
    run_id: str
    digest: str
    prefix: str

    @property
    def record_count(self) -> int:
        return sum(len(part.records) for part in self.collections)

    def records(self) -> list[PlannedRecord]:
        out: list[PlannedRecord] = []
        for part in self.collections:
            out.extend(part.records)
        return out

    def expect_mismatches(self) -> list[str]:
        """Compare generated cardinalities with the scenario "expect" block."""
        problems: list[str] = []
        for kind, expected in sorted(self.scenario.expect.items()):
            actual = self.totals.get(kind, 0)
            if actual != expected:
                problems.append(f"{kind}: expected {expected}, plan builds {actual}")
        for kind, actual in sorted(self.totals.items()):
            if kind not in self.scenario.expect:
                problems.append(f"{kind}: plan builds {actual} but expect does not mention it")
        return problems


def build_plan(scenario: Scenario) -> Plan:
    """Expand *scenario* into deterministic records, in declaration order."""
    by_id: dict[str, CollectionPlan] = {}
    totals: dict[str, int] = {}
    out: list[CollectionPlan] = []
    seen_keys: dict[str, str] = {}

    for collection in scenario.collections:
        kind = collection.kind
        if kind not in KIND_PATHS:
            raise PlanError(f"collection {collection.id!r}: unknown kind {kind!r}")
        path = scenario.endpoints.get(kind, KIND_PATHS[kind])

        parent_plan = None
        if collection.per_parent:
            if collection.parent not in by_id:
                raise PlanError(
                    f"collection {collection.id!r}: per_parent needs a declared parent "
                    f"(got {collection.parent!r})"
                )
            parent_plan = by_id[collection.parent]
            parent_records = list(parent_plan.records)
            if not parent_records:
                raise PlanError(f"collection {collection.id!r}: parent produced no records")
        else:
            parent_records = []

        records: list[PlannedRecord] = []
        gindex = 0
        if collection.per_parent and parent_plan is not None:
            for parent in parent_records:
                for local in range(1, collection.count + 1):
                    gindex += 1
                    record = _make_record(
                        scenario,
                        collection,
                        local=local,
                        gindex=gindex,
                        parent=parent,
                        parent_count=len(parent_records),
                    )
                    records.append(record)
        else:
            for local in range(1, collection.count + 1):
                gindex += 1
                parent = None
                if collection.parent:
                    target = by_id.get(collection.parent)
                    if target is None or not target.records:
                        raise PlanError(
                            f"collection {collection.id!r}: parent {collection.parent!r} "
                            "has no records"
                        )
                    parent = target.records[(local - 1) % len(target.records)]
                record = _make_record(
                    scenario,
                    collection,
                    local=local,
                    gindex=gindex,
                    parent=parent,
                    parent_count=len(parent_records),
                )
                records.append(record)

        for record in records:
            previous = seen_keys.get(record.external_key)
            if previous is not None:
                raise PlanError(
                    "duplicate external_key %r produced by collections %r and %r"
                    % (record.external_key, previous, collection.id)
                )
            seen_keys[record.external_key] = collection.id

        part = CollectionPlan(
            collection=collection,
            kind=kind,
            path=path,
            records=tuple(records),
        )
        by_id[collection.id] = part
        out.append(part)
        totals[kind] = totals.get(kind, 0) + len(records)

    digest = _plan_digest(out)
    run_id = run_id_for(scenario.name, digest)
    return Plan(
        scenario=scenario,
        collections=tuple(out),
        totals=totals,
        run_id=run_id,
        digest=digest,
        prefix=f"e2e:{scenario.name}:",
    )


def run_id_for(scenario_name: str, digest: str) -> str:
    """Stable batch id: same scenario content -> same run id -> same batch."""
    return "seed-%s-%s" % (scenario_name, digest[:8])


def _plan_digest(collections: list[CollectionPlan]) -> str:
    hasher = hashlib.sha256()
    for part in collections:
        for record in part.records:
            line = "|".join(
                (
                    part.collection.id,
                    record.external_key,
                    json.dumps(record.fields, sort_keys=True, ensure_ascii=False),
                    json.dumps(record.link_exprs, ensure_ascii=False),
                )
            )
            hasher.update(line.encode("utf-8"))
            hasher.update(b"\n")
        hasher.update(("collection:" + part.collection.id + "\n").encode("utf-8"))
    return hasher.hexdigest()


def _make_record(
    scenario: Scenario,
    collection: Collection,
    local: int,
    gindex: int,
    parent: PlannedRecord | None,
    parent_count: int,
) -> PlannedRecord:
    names = {
        "index": local,
        "gindex": gindex,
        "parent_index": parent.index if parent else 0,
        "parent_count": parent_count,
        "count": collection.count,
    }
    parent_fields = dict(parent.fields) if parent else {}

    external_key = "e2e:%s:%s" % (
        scenario.name,
        render_template(collection.external_key, names, scenario.pools, parent_fields),
    )
    if collection.per_parent and collection.count > 1:
        if not (
            "{parent_index" in collection.external_key
            or "{parent_code" in collection.external_key
        ):
            raise PlanError(
                "collection %r: external_key must include {parent_index} or "
                "{parent_code} when per_parent is set" % collection.id
            )

    fields = {
        key: _render_value(value, names, scenario.pools, parent_fields)
        for key, value in collection.fields.items()
    }
    link_exprs: list[tuple[str, str, str]] = []
    if parent is not None and collection.parent_ref and collection.parent:
        link_exprs.append((collection.parent_ref, collection.parent, str(parent.index)))
    for link in collection.links:
        link_exprs.append((link.field, link.collection, link.index))
    for field, target, expression in link_exprs:
        if field in fields:
            raise PlanError(
                "collection %r: field %r is both a template field and a link"
                % (collection.id, field)
            )

    return PlannedRecord(
        collection=collection.id,
        kind=collection.kind,
        index=local,
        gindex=gindex,
        parent_index=parent.index if parent else None,
        parent_collection=collection.parent,
        external_key=external_key,
        fields=fields,
        link_exprs=tuple(link_exprs),
    )


def _render_value(
    value: Any, names: dict[str, int], pools: dict[str, list[Any]], parent_fields: dict[str, Any]
) -> Any:
    if isinstance(value, str):
        return render_template(value, names, pools, parent_fields)
    if isinstance(value, list):
        return [_render_value(item, names, pools, parent_fields) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _render_value(item, names, pools, parent_fields)
            for key, item in value.items()
        }
    return value


def render_template(
    template: str,
    names: dict[str, int],
    pools: dict[str, list[Any]],
    parent_fields: dict[str, Any] | None = None,
) -> Any:
    """Render one template string. Returns a non-str value for "=expr" templates."""
    parent_fields = parent_fields or {}
    if template.startswith("="):
        return eval_expr(template[1:], names)

    def substitute(match: re.Match[str]) -> str:
        if match.group(1):
            mode, pool_name = match.group(1), match.group(2)
            pool = pools.get(pool_name)
            if not pool:
                raise PlanError("template references unknown pool %r" % pool_name)
            if mode == "parent_cycle":
                base = names.get("parent_index", 0)
                if base < 1:
                    raise PlanError("parent_cycle needs a parent record")
            else:
                base = names.get("index", 1)
            return str(pool[(base - 1) % len(pool)])

        field = match.group(3)
        width = match.group(4)
        if field in ("index", "gindex", "parent_index", "parent_count"):
            number = int(names.get(field, 0))
            return ("%0" + width + "d") % number if width else str(number)
        if field == "parent_code":
            if "code" not in parent_fields:
                raise PlanError("parent_code requires the parent to declare a code field")
            return str(parent_fields["code"])
        if field == "scenario":
            return str(names.get("scenario", ""))
        raise PlanError("unknown template placeholder {%s}" % field)

    if "{" not in template:
        return template
    rendered = _TOKEN.sub(substitute, template)
    if "{" in rendered and _TOKEN.search(template) is None:
        raise PlanError("template %r contains an unsupported placeholder" % template)
    return rendered


def eval_expr(expression: str, names: dict[str, int]) -> Any:
    """Evaluate the whitelisted arithmetic subset used by scenario templates."""
    expression = expression.strip()
    if not expression:
        raise PlanError("empty expression")
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:  # pragma: no cover - surfaced as PlanError
        raise PlanError("invalid expression %r: %s" % (expression, exc)) from exc

    def visit(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or isinstance(node.value, (int, float)):
                return node.value
            raise PlanError("expression %r only allows numeric constants" % expression)
        if isinstance(node, ast.Name):
            if not _NAME_RE.match(node.id):
                raise PlanError("expression %r uses an invalid name" % expression)
            if node.id not in names:
                raise PlanError(
                    "expression %r uses unknown name %r (available: %s)"
                    % (expression, node.id, ", ".join(sorted(names)))
                )
            return names[node.id]
        if isinstance(node, ast.BinOp):
            handler = _BIN_OPS.get(type(node.op))
            if handler is None:
                raise PlanError("expression %r uses an unsupported operator" % expression)
            return handler(visit(node.left), visit(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -visit(node.operand)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not visit(node.operand)
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            handler = _CMP_OPS.get(type(node.ops[0]))
            if handler is None:
                raise PlanError("expression %r uses an unsupported comparison" % expression)
            return handler(visit(node.left), visit(node.comparators[0]))
        if isinstance(node, ast.BoolOp):
            values = [visit(value) for value in node.values]
            if isinstance(node.op, ast.And):
                return all(values)
            if isinstance(node.op, ast.Or):
                return any(values)
            raise PlanError("expression %r uses an unsupported boolean operator" % expression)
        raise PlanError(
            "expression %r uses unsupported syntax (%s)" % (expression, type(node).__name__)
        )

    return visit(tree)
