"""Seed execution engine: plan -> idempotent writes -> verification.

The runner is deliberately sequential: object creation order is the dependency
order declared by the scenario. Two different keys are involved and they are not
the same thing:

* external_key (e2e:<scenario>:<collection>/<index>) is the natural key of the
  record; the API rejects a second live object with the same value, so a re-seed
  is a harmless 409 counted as skipped (the ticket's cross-batch de-duplication
  requirement).
* the Idempotency-Key header is derived as
  sha256(scenario:run_id:object_type:external_key); it protects a retry of the
  same batch and, because the batch id is part of the digest, it never swallows
  a write that belongs to a different batch.
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .config import ConfigError
from .endpoints import KIND_PATHS
from .http_client import HttpClient
from .plan import Plan, PlannedRecord, eval_expr, render_template
from .report import table

__all__ = [
    "PrerequisiteError",
    "KindCounters",
    "VerifyRow",
    "SeedOutcome",
    "SeedRunner",
    "collection_prefix",
]


def _tenant_code(code: str, run_id: str) -> str:
    """Deterministic per-batch tenant code, e.g. DEMO-ORG + '-BATCH-B'."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", run_id).strip("-").upper()
    return "%s-%s" % (code, slug[:24]) if slug else code


class PrerequisiteError(RuntimeError):
    """A scenario that this one builds on has not been seeded yet: exit code 4."""


@dataclass
class KindCounters:
    created: int = 0
    skipped: int = 0
    failed: int = 0
    fallback: int = 0
    already_present: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "created": self.created,
            "skipped": self.skipped,
            "failed": self.failed,
            "fallback": self.fallback,
            "already_present": self.already_present,
        }

    def add(self, other: "KindCounters") -> None:
        self.created += other.created
        self.skipped += other.skipped
        self.failed += other.failed
        self.fallback += other.fallback
        self.already_present += other.already_present


@dataclass
class VerifyRow:
    kind: str
    expected: int
    actual: int

    @property
    def ok(self) -> bool:
        return self.expected == self.actual

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "expected": self.expected, "actual": self.actual, "ok": self.ok}


@dataclass
class SeedOutcome:
    run_id: str
    elapsed: float
    dry_run: bool
    planned: int
    counters: dict[str, KindCounters]
    actions: list[dict[str, Any]] = field(default_factory=list)
    verify: list[VerifyRow] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    imports: dict[str, int] = field(default_factory=dict)

    @property
    def created(self) -> int:
        return sum(item.created for item in self.counters.values())

    @property
    def skipped(self) -> int:
        return sum(item.skipped for item in self.counters.values())

    @property
    def failed(self) -> int:
        return sum(item.failed for item in self.counters.values())

    @property
    def fallback(self) -> int:
        return sum(item.fallback for item in self.counters.values())

    @property
    def verify_ok(self) -> bool:
        return all(row.ok for row in self.verify)

    @property
    def ok(self) -> bool:
        return self.failed == 0 and not self.errors and self.verify_ok

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "dry_run": self.dry_run,
            "planned": self.planned,
            "elapsed_seconds": round(self.elapsed, 3),
            "totals": {
                "created": self.created,
                "skipped": self.skipped,
                "failed": self.failed,
                "fallback": self.fallback,
            },
            "objects": {kind: counters.as_dict() for kind, counters in self.counters.items()},
            "imports": self.imports,
            "actions": self.actions,
            "verify": [row.as_dict() for row in self.verify],
            "errors": self.errors,
            "ok": self.ok,
        }


def collection_prefix(prefix: str, collection_external_key: str) -> str:
    """Natural-key prefix of one collection, used to page only its rows."""
    key = collection_external_key
    cut = key.find("{")
    if cut >= 0:
        key = key[:cut]
    key = key.rstrip("/")
    return prefix + key + ("/" if cut >= 0 else "")


def batch_prefix(plan: Plan, run_id: str | None) -> str:
    """Namespace of a batch.

    The derived run id keeps the scenario namespace, so re-seeding after a
    scenario edit still finds the previous rows. An explicit --run-id opens a
    separate namespace, which is what lets two batches of the same scenario
    coexist and be cleaned up independently.
    """
    if run_id:
        return "e2e:%s:" % run_id
    return plan.prefix


class SeedRunner:
    def __init__(
        self,
        plan: Plan,
        client: HttpClient,
        run_id: str | None = None,
        dry_run: bool = False,
        verify: bool = True,
        strict_business: bool = False,
        verbose: bool = False,
        prefix: str | None = None,
    ) -> None:
        self.plan = plan
        self.scenario = plan.scenario
        self.client = client
        self.run_id = run_id or plan.run_id
        self.prefix = prefix or batch_prefix(plan, run_id)
        self.dry_run = dry_run
        self.do_verify = verify
        self.strict_business = strict_business
        self.verbose = verbose
        self.ids: dict[str, list[str | None]] = {}
        self.counters: dict[str, KindCounters] = {
            kind: KindCounters() for kind in plan.totals
        }
        self.errors: list[str] = []
        self.actions: list[dict[str, Any]] = []
        self.imports: dict[str, int] = {}

    # -- public ------------------------------------------------------------
    def run(self) -> SeedOutcome:
        started = time.perf_counter()
        self._check_actions()
        self._resolve_imports()
        for part in self.plan.collections:
            self._run_collection(part)
        self._run_actions()
        # a dry run creates nothing, so there is nothing to verify
        rows = self._verify() if (self.do_verify and not self.dry_run) else []
        return SeedOutcome(
            run_id=self.run_id,
            elapsed=time.perf_counter() - started,
            dry_run=self.dry_run,
            planned=self.plan.record_count,
            counters=self.counters,
            actions=self.actions,
            verify=rows,
            errors=self.errors,
            imports=self.imports,
        )

    # -- phases ------------------------------------------------------------
    def _check_actions(self) -> None:
        admin_actions = [action for action in self.scenario.actions if action.via == "admin"]
        if admin_actions and self.strict_business:
            names = ", ".join(action.id for action in admin_actions)
            raise ConfigError(
                "--strict-business forbids the management fallback, but this scenario needs "
                "it for: %s (drop the flag or wait for the business publish endpoint)" % names
            )

    def _resolve_imports(self) -> None:
        for name, spec in self.scenario.imports.items():
            path = self.scenario.endpoints.get(spec.kind) or KIND_PATHS[spec.kind]
            if spec.external_key:
                response = self.client.get(
                    path, params={"external_key": spec.external_key, "limit": 2}
                )
                if not response.ok:
                    raise PrerequisiteError(
                        "cannot resolve import %r (%s): HTTP %s"
                        % (name, spec.external_key, response.status)
                    )
                items = (response.payload or {}).get("items") or []
                if len(items) != 1:
                    raise PrerequisiteError(
                        "scenario %r needs %s %r, which does not exist yet; run the "
                        "prerequisite scenario first (expected external_key %r)"
                        % (self.scenario.name, spec.kind, name, spec.external_key)
                    )
                self.ids[name] = [items[0]["id"]]
                self.imports[name] = 1
                continue
            items = self.client.list_all(path, prefix=spec.external_key_prefix)
            if not items:
                raise PrerequisiteError(
                    "scenario %r needs %s objects under %r, but none exist; run the "
                    "prerequisite scenario first"
                    % (self.scenario.name, spec.kind, spec.external_key_prefix)
                )
            self.ids[name] = [item["id"] for item in items]
            self.imports[name] = len(items)

    def _run_collection(self, part) -> None:
        collection = part.collection
        counters = self.counters.setdefault(part.kind, KindCounters())
        prefix = collection_prefix(self.prefix, collection.external_key)
        existing = {
            item["external_key"]: item["id"]
            for item in self.client.list_all(part.path, prefix=prefix)
        }
        if self.verbose:
            print(
                "  %-14s %-18s planned=%d existing=%d"
                % (collection.id, part.kind, len(part.records), len(existing)),
                flush=True,
            )
        ids: list[str | None] = []
        for record in part.records:
            key = self._external_key(record)
            known = existing.get(key)
            if known is not None:
                ids.append(known)
                counters.skipped += 1
                counters.already_present += 1
                continue
            if self.dry_run:
                ids.append(None)
                counters.created += 1
                continue
            try:
                body = self._payload_for(record)
            except PrerequisiteError as exc:
                ids.append(None)
                counters.failed += 1
                self.errors.append("%s %s: %s" % (record.collection, record.external_key, exc))
                continue
            response = self.client.post(
                part.path,
                body,
                idempotency_key=self._idempotency_key(record),
                extra_headers={"X-E2E-Batch": self.run_id},
            )
            if response.status in (200, 201):
                object_id = (response.payload or {}).get("id") if isinstance(response.payload, dict) else None
                if not object_id:
                    raise RuntimeError(
                        "stub returned %d without an id for %s"
                        % (response.status, record.external_key)
                    )
                ids.append(object_id)
                counters.created += 1
                continue
            code = ""
            if isinstance(response.payload, dict):
                error = response.payload.get("error") or {}
                code = str(error.get("code") or "")
            if response.status == 409 and code == "DUPLICATE_EXTERNAL_KEY":
                ids.append(self._lookup_id(part.path, key))
                counters.skipped += 1
                continue
            ids.append(None)
            counters.failed += 1
            self.errors.append(
                "%s %s: HTTP %s %s"
                % (
                    record.collection,
                    key,
                    response.status,
                    self.client._describe(response.payload),
                )
            )
        self.ids[collection.id] = ids

    def _run_actions(self) -> None:
        for action in self.scenario.actions:
            part = next(
                (item for item in self.plan.collections if item.collection.id == action.collection),
                None,
            )
            if part is None:
                raise ConfigError("action %r targets an unknown collection" % action.id)
            counters = self.counters.setdefault(part.kind, KindCounters())
            if action.via == "admin":
                counters.fallback += 1
            target_ids = self.ids.get(action.collection) or []
            calls = 0
            failures = 0
            if not self.dry_run:
                for object_id in target_ids:
                    if not object_id:
                        failures += 1
                        continue
                    response = self.client.post(
                        action.path.format(id=object_id),
                        body={},
                        idempotency_key=self._action_idempotency_key(action.id, object_id),
                    )
                    calls += 1
                    if not response.ok:
                        failures += 1
                        self.errors.append(
                            "action %s on %s: HTTP %s %s"
                            % (
                                action.id,
                                object_id,
                                response.status,
                                self.client._describe(response.payload),
                            )
                        )
            self.actions.append(
                {
                    "id": action.id,
                    "collection": action.collection,
                    "via": action.via,
                    "calls": calls,
                    "failures": failures,
                    "status": "dry-run" if self.dry_run else ("ok" if failures == 0 else "failed"),
                }
            )

    def _verify(self) -> list[VerifyRow]:
        rows: list[VerifyRow] = []
        for kind, expected in self.scenario.expect.items():
            path = self.scenario.endpoints.get(kind) or KIND_PATHS[kind]
            response = self.client.get(
                path, params={"external_key_prefix": self.prefix, "limit": 1}
            )
            if response.ok and isinstance(response.payload, dict):
                actual = int(response.payload.get("total", -1))
            else:
                actual = -1
            rows.append(VerifyRow(kind=kind, expected=expected, actual=actual))
        return rows

    # -- helpers -----------------------------------------------------------
    def _external_key(self, record: PlannedRecord) -> str:
        """Natural key, re-namespaced when the batch runs under an explicit run id."""
        if self.prefix == self.plan.prefix:
            return record.external_key
        return self.prefix + record.external_key[len(self.plan.prefix):]

    def _action_idempotency_key(self, action_id: str, object_id: str) -> str:
        """Retry key for an activation: same batch + same action + same object."""
        material = "%s:%s:action:%s:%s" % (
            self.scenario.name,
            self.run_id,
            action_id,
            object_id,
        )
        return "sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _idempotency_key(self, record: PlannedRecord) -> str:
        """Retry key for one write: same batch + same object -> same key.

        The batch id is part of the digest, so two independent batches that
        happen to share an object type never collapse into one another.
        """
        material = "%s:%s:%s:%s" % (
            self.scenario.name,
            self.run_id,
            record.kind,
            self._external_key(record),
        )
        return "sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _payload_for(self, record: PlannedRecord) -> dict[str, Any]:
        body: dict[str, Any] = dict(record.fields)
        for field_name, target, expression in record.link_exprs:
            target_ids = self.ids.get(target)
            if not target_ids:
                raise PrerequisiteError(
                    "link target %r is not resolved (parent collection missing?)" % target
                )
            index = self._resolve_index(record, expression, len(target_ids))
            value = target_ids[index - 1]
            if value is None:
                raise PrerequisiteError(
                    "link target %r record %d was not created, so the reference cannot be set"
                    % (target, index)
                )
            body[field_name] = value
        body["external_key"] = self._external_key(record)
        body["run_id"] = self.run_id
        if record.kind == "organization" and self.prefix != self.plan.prefix:
            # two independent batches are two tenants: the business code of the tenant
            # itself is globally unique, so an explicit run id gets its own suffix
            # (deterministic, so re-running the same run id stays idempotent)
            body["code"] = _tenant_code(str(body.get("code") or "E2E-ORG"), self.run_id)
        return body

    def _resolve_index(self, record: PlannedRecord, expression: str, count: int) -> int:
        names = {
            "index": record.index,
            "gindex": record.gindex,
            "parent_index": record.parent_index or 0,
            "parent_count": count,
            "count": count,
        }
        if expression.startswith("="):
            value = int(eval_expr(expression[1:], names))
        elif expression.startswith("{"):
            value = int(render_template(expression, names, self.scenario.pools))
        else:
            value = int(expression)
        if value < 1 or value > count:
            value = (value - 1) % count + 1
        return value

    def _lookup_id(self, path: str, external_key: str) -> str | None:
        response = self.client.get(
            path, params={"external_key": external_key, "limit": 2}
        )
        if not response.ok:
            return None
        items = (response.payload or {}).get("items") or []
        if len(items) == 1:
            return items[0]["id"]
        return None


def render_seed_report(outcome: SeedOutcome, order: list[str]) -> str:
    """Human table: per object kind created / skipped / failed / fallback."""
    rows = []
    seen: set[str] = set()
    for kind in order:
        if kind in seen:
            continue
        seen.add(kind)
        counters = outcome.counters.get(kind)
        if counters is None:
            continue
        rows.append(
            (
                kind,
                counters.created,
                counters.skipped,
                counters.failed,
                counters.fallback,
            )
        )
    rows.append(
        (
            "TOTAL",
            outcome.created,
            outcome.skipped,
            outcome.failed,
            outcome.fallback,
        )
    )
    return table(["object", "created", "skipped", "failed", "fallback"], rows)
