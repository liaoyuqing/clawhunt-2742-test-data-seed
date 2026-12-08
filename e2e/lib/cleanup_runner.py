"""Batch cleanup engine: soft delete through business APIs, hard purge in test.

The order matters twice. Children must be soft deleted before parents, because
the business delete endpoint refuses to orphan live rows; and the hard purge
runs only after every soft delete, so a half-finished cleanup never destroys
rows that still have live children in another batch.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import Any

from .endpoints import DELETE_ORDER, KIND_PATHS
from .http_client import HttpClient
from .report import table

__all__ = ["KindCleanup", "CleanupOutcome", "CleanupRunner", "render_cleanup_report"]

_ORDER_INDEX = {kind: position for position, kind in enumerate(DELETE_ORDER)}


@dataclass
class KindCleanup:
    found: int = 0
    soft_deleted: int = 0
    already_deleted: int = 0
    blocked: int = 0
    purged: int = 0
    remaining: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "soft_deleted": self.soft_deleted,
            "already_deleted": self.already_deleted,
            "blocked": self.blocked,
            "purged": self.purged,
            "remaining": self.remaining,
            "errors": self.errors,
        }


@dataclass
class CleanupOutcome:
    run_id: str
    dry_run: bool
    elapsed: float
    kinds: dict[str, KindCleanup]
    overall_before: dict[str, int]
    overall_after: dict[str, int]
    remaining_total: int
    errors: list[str]
    purged_total: int = 0

    @property
    def found_total(self) -> int:
        return sum(item.found for item in self.kinds.values())

    @property
    def soft_deleted_total(self) -> int:
        return sum(item.soft_deleted for item in self.kinds.values())

    @property
    def blocked_total(self) -> int:
        return sum(item.blocked for item in self.kinds.values())

    @property
    def ok(self) -> bool:
        # a dry-run proves what would be deleted, so a non-empty batch is the expected
        # result there; only a real run must leave the batch empty
        if self.errors:
            return False
        return self.dry_run or self.remaining_total == 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "dry_run": self.dry_run,
            "elapsed_seconds": round(self.elapsed, 3),
            "totals": {
                "found": self.found_total,
                "soft_deleted": self.soft_deleted_total,
                "purged": self.purged_total,
                "blocked": self.blocked_total,
                "remaining": self.remaining_total,
            },
            "kinds": {kind: item.as_dict() for kind, item in self.kinds.items()},
            "overall_before": self.overall_before,
            "overall_after": self.overall_after,
            "errors": self.errors,
            "ok": self.ok,
        }


class CleanupRunner:
    def __init__(
        self,
        run_id: str,
        client: HttpClient,
        endpoints: dict[str, str] | None = None,
        dry_run: bool = False,
        verbose: bool = False,
    ) -> None:
        if not run_id:
            raise ValueError("run_id is required")
        self.run_id = run_id
        self.client = client
        self.endpoints = dict(endpoints or {})
        self.dry_run = dry_run
        self.verbose = verbose
        self.errors: list[str] = []

    def run(self) -> CleanupOutcome:
        started = time.perf_counter()
        overall_before = self._overall_counts()
        items = self._fetch_batch()
        kinds: dict[str, KindCleanup] = {}

        for item in sorted(items, key=self._sort_key):
            kind = item.get("kind") or ""
            stats = kinds.setdefault(kind, KindCleanup())
            stats.found += 1
            if self.dry_run:
                continue
            if item.get("deleted_at"):
                stats.already_deleted += 1
                continue
            path = self._path_for(kind)
            if not path:
                stats.errors.append("no business endpoint registered for kind %r" % kind)
                self.errors.append("unknown kind %r in batch %s" % (kind, self.run_id))
                continue
            response = self.client.delete("%s/%s" % (path, item["id"]))
            if response.ok:
                stats.soft_deleted += 1
                continue
            if response.status == 404:
                stats.already_deleted += 1
                continue
            message = self.client._describe(response.payload)
            stats.blocked += 1
            stats.errors.append("%s %s: HTTP %s %s" % (kind, item["id"], response.status, message))
            if len(self.errors) < 50:
                self.errors.append(
                    "%s %s: HTTP %s %s" % (kind, item["external_key"], response.status, message)
                )

        purged_total = 0
        if not self.dry_run:
            purged = self._purge()
            for kind, count in (purged.get("purged") or {}).items():
                stats = kinds.setdefault(kind, KindCleanup())
                stats.purged = int(count)
                purged_total += int(count)
            for kind, count in (purged.get("live_remaining") or {}).items():
                stats = kinds.setdefault(kind, KindCleanup())
                stats.remaining = int(count)

        remaining_total = self._remaining_total()
        return CleanupOutcome(
            run_id=self.run_id,
            dry_run=self.dry_run,
            elapsed=time.perf_counter() - started,
            kinds=kinds,
            overall_before=overall_before,
            overall_after=self._overall_counts(),
            remaining_total=remaining_total,
            errors=self.errors,
            purged_total=purged_total,
        )

    # -- helpers -----------------------------------------------------------
    def _sort_key(self, item: dict[str, Any]) -> tuple[int, str]:
        return (_ORDER_INDEX.get(item.get("kind") or "", len(DELETE_ORDER)), item.get("external_key") or "")

    def _path_for(self, kind: str) -> str | None:
        return self.endpoints.get(kind) or KIND_PATHS.get(kind)

    def _fetch_batch(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        offset = 0
        while True:
            response = self.client.get(
                "/api/v1/_test/objects",
                params={
                    "run_id": self.run_id,
                    "include_deleted": "1",
                    "limit": 200,
                    "offset": offset,
                },
            )
            if not response.ok:
                raise RuntimeError(
                    "cannot list batch %s: HTTP %s %s"
                    % (self.run_id, response.status, self.client._describe(response.payload))
                )
            page = response.payload or {}
            batch = page.get("items") or []
            items.extend(batch)
            total = int(page.get("total") or 0)
            offset += len(batch)
            if not batch or offset >= total:
                break
        return items

    def _purge(self) -> dict[str, Any]:
        material = "cleanup:%s:purge:%s" % (self.run_id, self.run_id)
        key = "sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()
        response = self.client.post(
            "/api/v1/_test/cleanup",
            body={"run_id": self.run_id},
            idempotency_key=key,
        )
        if not response.ok:
            raise RuntimeError(
                "hard purge failed for %s: HTTP %s %s"
                % (self.run_id, response.status, self.client._describe(response.payload))
            )
        return response.payload or {}

    def _remaining_total(self) -> int:
        response = self.client.get(
            "/api/v1/_test/objects",
            params={"run_id": self.run_id, "include_deleted": "1", "limit": 1},
        )
        if not response.ok:
            return -1
        return int((response.payload or {}).get("total") or 0)

    def _overall_counts(self) -> dict[str, int]:
        response = self.client.get("/api/v1/_test/stats")
        if not response.ok:
            return {}
        return dict((response.payload or {}).get("counts") or {})


def render_cleanup_report(outcome: CleanupOutcome) -> str:
    order = [
        kind
        for kind in DELETE_ORDER
        if kind in outcome.kinds
    ] + sorted(kind for kind in outcome.kinds if kind not in DELETE_ORDER)
    rows = []
    for kind in order:
        stats = outcome.kinds[kind]
        rows.append(
            (
                kind,
                stats.found,
                stats.soft_deleted,
                stats.already_deleted,
                stats.blocked,
                stats.purged,
                stats.remaining,
            )
        )
    rows.append(
        (
            "TOTAL",
            outcome.found_total,
            outcome.soft_deleted_total,
            sum(item.already_deleted for item in outcome.kinds.values()),
            outcome.blocked_total,
            outcome.purged_total,
            outcome.remaining_total,
        )
    )
    return table(
        ["object", "found", "soft-del", "already", "blocked", "purged", "remaining"],
        rows,
    )
