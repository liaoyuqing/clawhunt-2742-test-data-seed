"""Scenario schema: loading, validation and the resolved model.

One scenario YAML describes a deterministic data set. Every collection gets:

  id              unique name used by parent / links / actions
  kind            object kind, must exist in e2e.lib.endpoints.KIND_PATHS
  count           records to create (per parent when per_parent is set)
  external_key    template for the natural key, must be unique per record
  fields          payload templates (see e2e.lib.plan for the template syntax)
  parent          optional: id of the collection that owns these records
  parent_ref      payload field that receives the parent id (needs parent)
  per_parent      true: count is per parent record, false/absent: absolute
  links           extra references: field <- collection at a computed index

The scenario also declares imports (records another scenario already created),
expect (cardinality assertions used by seed.py --verify) and actions (version
activation calls executed once per collection).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import endpoints
from .yamlload import load_file

__all__ = [
    "ScenarioError",
    "Link",
    "Collection",
    "Action",
    "ImportSpec",
    "Scenario",
    "load_scenario",
    "scenario_path",
    "available_scenarios",
]

SCENARIO_DIR = Path(__file__).resolve().parents[1] / "scenarios"
SCENARIO_NAMES = ("baseline", "loop1", "loop2", "loop3", "loop4", "sales")

_TOP_KEYS = {
    "scenario",
    "title",
    "description",
    "requires",
    "pools",
    "collections",
    "expect",
    "imports",
    "actions",
    "endpoints",
}
_COLLECTION_KEYS = {
    "id",
    "kind",
    "count",
    "per_parent",
    "parent",
    "parent_ref",
    "external_key",
    "fields",
    "links",
}
_LINK_KEYS = {"field", "collection", "index"}
_IMPORT_KEYS = {"kind", "external_key", "external_key_prefix"}
_ACTION_KEYS = {"id", "collection", "path", "method", "via"}


class ScenarioError(ValueError):
    """Raised when a scenario file is malformed or internally inconsistent."""


@dataclass(frozen=True)
class Link:
    field: str
    collection: str
    index: str = "1"


@dataclass(frozen=True)
class Collection:
    id: str
    kind: str
    count: int
    external_key: str
    fields: dict[str, Any]
    per_parent: bool = False
    parent: str | None = None
    parent_ref: str | None = None
    links: tuple[Link, ...] = ()


@dataclass(frozen=True)
class Action:
    id: str
    collection: str
    path: str
    method: str = "POST"
    via: str = "admin"


@dataclass(frozen=True)
class ImportSpec:
    name: str
    kind: str
    external_key: str | None = None
    external_key_prefix: str | None = None


@dataclass(frozen=True)
class Scenario:
    name: str
    title: str
    description: str
    requires: tuple[str, ...]
    pools: dict[str, list[Any]]
    collections: tuple[Collection, ...]
    expect: dict[str, int]
    imports: dict[str, ImportSpec]
    actions: tuple[Action, ...]
    endpoints: dict[str, str]
    source: Path
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


def available_scenarios() -> list[str]:
    """Scenario names that ship with the repository, in delivery order."""
    return [name for name in SCENARIO_NAMES if (SCENARIO_DIR / f"{name}.yaml").is_file()]


def scenario_path(name: str) -> Path:
    if name not in SCENARIO_NAMES:
        raise ScenarioError(
            "unknown scenario %r; expected one of: %s" % (name, ", ".join(SCENARIO_NAMES))
        )
    path = SCENARIO_DIR / f"{name}.yaml"
    if not path.is_file():
        raise ScenarioError("scenario file is missing: %s" % path)
    return path


def load_scenario(name: str) -> Scenario:
    path = scenario_path(name)
    try:
        raw = load_file(path)
    except ValueError as exc:
        raise ScenarioError(str(exc)) from exc
    return parse_scenario(raw, path)


def parse_scenario(raw: Any, source: Path | str = "<memory>") -> Scenario:
    source = Path(source)
    if not isinstance(raw, dict):
        raise ScenarioError(f"{source}: top level must be a mapping")

    unknown = set(raw) - _TOP_KEYS
    if unknown:
        raise ScenarioError(f"{source}: unknown top-level keys: {sorted(unknown)}")

    name = _require_str(raw, "scenario", source)
    if name not in SCENARIO_NAMES:
        raise ScenarioError(
            f"{source}: scenario must be one of {SCENARIO_NAMES}, got {name!r}"
        )
    title = _require_str(raw, "title", source)
    description = str(raw.get("description") or "").strip()

    requires = raw.get("requires") or []
    if not isinstance(requires, list) or not all(isinstance(x, str) for x in requires):
        raise ScenarioError(f"{source}: requires must be a list of scenario names")

    pools_raw = raw.get("pools") or {}
    if not isinstance(pools_raw, dict):
        raise ScenarioError(f"{source}: pools must be a mapping")
    pools: dict[str, list[Any]] = {}
    for pool_name, values in pools_raw.items():
        if not isinstance(values, list) or not values:
            raise ScenarioError(f"{source}: pool {pool_name!r} must be a non-empty list")
        pools[str(pool_name)] = list(values)

    collections_raw = raw.get("collections")
    if not isinstance(collections_raw, list) or not collections_raw:
        raise ScenarioError(f"{source}: collections must be a non-empty list")
    collections: list[Collection] = []
    seen_ids: set[str] = set()
    for entry in collections_raw:
        collection = _parse_collection(entry, source)
        if collection.id in seen_ids:
            raise ScenarioError(f"{source}: duplicate collection id {collection.id!r}")
        seen_ids.add(collection.id)
        collections.append(collection)
    _check_parent_order(collections, source)

    imports_raw = raw.get("imports") or {}
    if not isinstance(imports_raw, dict):
        raise ScenarioError(f"{source}: imports must be a mapping")
    imports: dict[str, ImportSpec] = {}
    for import_name, spec in imports_raw.items():
        if not isinstance(spec, dict):
            raise ScenarioError(f"{source}: import {import_name!r} must be a mapping")
        unknown = set(spec) - _IMPORT_KEYS
        if unknown:
            raise ScenarioError(
                f"{source}: import {import_name!r} has unknown keys {sorted(unknown)}"
            )
        kind = spec.get("kind")
        if kind not in endpoints.KIND_PATHS:
            raise ScenarioError(
                f"{source}: import {import_name!r} uses unknown kind {kind!r}"
            )
        single = spec.get("external_key")
        prefix = spec.get("external_key_prefix")
        if bool(single) == bool(prefix):
            raise ScenarioError(
                f"{source}: import {import_name!r} needs exactly one of "
                "external_key / external_key_prefix"
            )
        imports[str(import_name)] = ImportSpec(
            name=str(import_name),
            kind=str(kind),
            external_key=str(single) if single else None,
            external_key_prefix=str(prefix) if prefix else None,
        )
    for collection in collections:
        for link in collection.links:
            if link.collection not in seen_ids and link.collection not in imports:
                raise ScenarioError(
                    f"{source}: collection {collection.id!r} links to unknown "
                    f"collection {link.collection!r}"
                )

    expect_raw = raw.get("expect") or {}
    if not isinstance(expect_raw, dict):
        raise ScenarioError(f"{source}: expect must be a mapping of kind -> count")
    expect: dict[str, int] = {}
    for kind, value in expect_raw.items():
        if kind not in endpoints.KIND_PATHS:
            raise ScenarioError(f"{source}: expect uses unknown kind {kind!r}")
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ScenarioError(f"{source}: expect[{kind!r}] must be a non-negative int")
        expect[str(kind)] = int(value)

    actions_raw = raw.get("actions") or []
    if not isinstance(actions_raw, list):
        raise ScenarioError(f"{source}: actions must be a list")
    actions: list[Action] = []
    action_ids: set[str] = set()
    for entry in actions_raw:
        if not isinstance(entry, dict):
            raise ScenarioError(f"{source}: each action must be a mapping")
        unknown = set(entry) - _ACTION_KEYS
        if unknown:
            raise ScenarioError(f"{source}: action has unknown keys {sorted(unknown)}")
        action = Action(
            id=str(entry.get("id") or ""),
            collection=str(entry.get("collection") or ""),
            path=str(entry.get("path") or ""),
            method=str(entry.get("method") or "POST").upper(),
            via=str(entry.get("via") or "admin"),
        )
        if not action.id or action.id in action_ids:
            raise ScenarioError(f"{source}: action id missing or duplicated: {action.id!r}")
        action_ids.add(action.id)
        if action.collection not in seen_ids:
            raise ScenarioError(
                f"{source}: action {action.id!r} targets unknown collection "
                f"{action.collection!r}"
            )
        if action.via not in ("admin", "business"):
            raise ScenarioError(f"{source}: action {action.id!r} has invalid via {action.via!r}")
        if not action.path.startswith("/api/"):
            raise ScenarioError(f"{source}: action {action.id!r} path must start with /api/")
        actions.append(action)

    endpoints_raw = raw.get("endpoints") or {}
    if not isinstance(endpoints_raw, dict):
        raise ScenarioError(f"{source}: endpoints must be a mapping of kind -> path")
    overrides: dict[str, str] = {}
    for kind, path in endpoints_raw.items():
        if kind not in endpoints.KIND_PATHS:
            raise ScenarioError(f"{source}: endpoints override uses unknown kind {kind!r}")
        if not isinstance(path, str) or not path.startswith("/api/"):
            raise ScenarioError(f"{source}: endpoints[{kind!r}] must start with /api/")
        overrides[str(kind)] = path

    return Scenario(
        name=name,
        title=title,
        description=description,
        requires=tuple(requires),
        pools=pools,
        collections=tuple(collections),
        expect=expect,
        imports=imports,
        actions=tuple(actions),
        endpoints=overrides,
        source=source,
        raw=raw,
    )


def _require_str(raw: dict[str, Any], key: str, source: Path) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ScenarioError(f"{source}: {key} is required and must be a string")
    return value.strip()


def _parse_collection(entry: Any, source: Path) -> Collection:
    if not isinstance(entry, dict):
        raise ScenarioError(f"{source}: each collection must be a mapping")
    unknown = set(entry) - _COLLECTION_KEYS
    if unknown:
        raise ScenarioError(f"{source}: collection has unknown keys {sorted(unknown)}")

    collection_id = _require_str(entry, "id", source)
    kind = _require_str(entry, "kind", source)
    if kind not in endpoints.KIND_PATHS:
        raise ScenarioError(f"{source}: collection {collection_id!r} uses unknown kind {kind!r}")

    count = entry.get("count")
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise ScenarioError(f"{source}: collection {collection_id!r} count must be >= 1")

    external_key = _require_str(entry, "external_key", source)
    if external_key.startswith("/"):
        raise ScenarioError(f"{source}: collection {collection_id!r} external_key must be relative")

    fields = entry.get("fields") or {}
    if not isinstance(fields, dict) or not fields:
        raise ScenarioError(f"{source}: collection {collection_id!r} needs a fields mapping")

    per_parent = entry.get("per_parent", False)
    if not isinstance(per_parent, bool):
        raise ScenarioError(f"{source}: collection {collection_id!r} per_parent must be a bool")

    parent = entry.get("parent")
    parent_ref = entry.get("parent_ref")
    if parent is not None and not isinstance(parent, str):
        raise ScenarioError(f"{source}: collection {collection_id!r} parent must be a string")
    if parent_ref is not None and not isinstance(parent_ref, str):
        raise ScenarioError(f"{source}: collection {collection_id!r} parent_ref must be a string")
    if (parent is None) != (parent_ref is None):
        raise ScenarioError(
            f"{source}: collection {collection_id!r} needs both parent and parent_ref"
        )
    if per_parent and parent is None:
        raise ScenarioError(
            f"{source}: collection {collection_id!r} sets per_parent without parent"
        )

    links_raw = entry.get("links") or []
    if not isinstance(links_raw, list):
        raise ScenarioError(f"{source}: collection {collection_id!r} links must be a list")
    links: list[Link] = []
    for link_entry in links_raw:
        if not isinstance(link_entry, dict):
            raise ScenarioError(f"{source}: links entries must be mappings")
        unknown = set(link_entry) - _LINK_KEYS
        if unknown:
            raise ScenarioError(f"{source}: link has unknown keys {sorted(unknown)}")
        link_field = _require_str(link_entry, "field", source)
        target = _require_str(link_entry, "collection", source)
        index = link_entry.get("index", "1")
        if isinstance(index, int) and not isinstance(index, bool):
            index = str(index)
        if not isinstance(index, str):
            raise ScenarioError(f"{source}: link index must be a string")
        links.append(Link(field=link_field, collection=target, index=index))

    return Collection(
        id=collection_id,
        kind=kind,
        count=int(count),
        external_key=external_key,
        fields=dict(fields),
        per_parent=per_parent,
        parent=parent,
        parent_ref=parent_ref,
        links=tuple(links),
    )


def _check_parent_order(collections: list[Collection], source: Path) -> None:
    seen: set[str] = set()
    for collection in collections:
        if collection.parent and collection.parent not in seen:
            raise ScenarioError(
                f"{source}: collection {collection.id!r} declares parent "
                f"{collection.parent!r} before it is defined (parents must come first)"
            )
        seen.add(collection.id)
