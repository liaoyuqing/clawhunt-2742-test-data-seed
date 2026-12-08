"""SQLite-backed store for the reference stub backend.

Everything the seed/cleanup tooling relies on lives here: external-key
uniqueness (the basis of idempotency), batch (run_id) tagging, soft delete with
dependent checks, and the test-environment hard purge.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from ..lib.endpoints import DEPENDENTS
from .schema import KIND_SPECS, SchemaError

__all__ = ["Store", "NotFound", "Conflict"]


class NotFound(LookupError):
    """404: the object does not exist (or was hard deleted)."""


class Conflict(RuntimeError):
    """409: uniqueness or referential integrity refused the write."""

    def __init__(self, message: str, code: str = "CONFLICT") -> None:
        super().__init__(message)
        self.code = code

    def as_error(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": str(self)}}


_SCHEMA = """
CREATE TABLE IF NOT EXISTS objects (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    external_key TEXT NOT NULL UNIQUE,
    run_id      TEXT,
    org_id      TEXT,
    site_id     TEXT,
    code        TEXT,
    payload     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    deleted_at  TEXT
);
CREATE INDEX IF NOT EXISTS ix_objects_kind ON objects (kind, deleted_at);
CREATE INDEX IF NOT EXISTS ix_objects_run ON objects (run_id);
CREATE TABLE IF NOT EXISTS requests (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     TEXT NOT NULL,
    method TEXT NOT NULL,
    path   TEXT NOT NULL,
    status INTEGER NOT NULL,
    idempotency_key TEXT
);
"""

_CODE_FIELDS = ("code", "username", "contract_no", "quote_no", "quote_number")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    """One SQLite connection, guarded by a lock (the stub is multi-threaded)."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # -- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- reads -------------------------------------------------------------
    def get(self, kind: str, object_id: str, include_deleted: bool = True) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM objects WHERE id = ? AND kind = ?", (object_id, kind)
            ).fetchone()
        if row is None or (not include_deleted and row["deleted_at"]):
            raise NotFound(f"{kind} {object_id} does not exist")
        return _row_to_item(row)

    def find_by_external_key(self, external_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM objects WHERE external_key = ?", (external_key,)
            ).fetchone()
        return _row_to_item(row) if row else None

    def list_objects(
        self,
        kind: str | None = None,
        run_id: str | None = None,
        external_key: str | None = None,
        external_key_prefix: str | None = None,
        include_deleted: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = []
        params: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if run_id:
            clauses.append("run_id = ?")
            params.append(run_id)
        if external_key:
            clauses.append("external_key = ?")
            params.append(external_key)
        if external_key_prefix:
            clauses.append("external_key LIKE ?")
            params.append(external_key_prefix.replace("%", "") + "%")
        if not include_deleted:
            clauses.append("deleted_at IS NULL")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            total = self._conn.execute(
                "SELECT COUNT(*) FROM objects" + where, params
            ).fetchone()[0]
            rows = self._conn.execute(
                "SELECT * FROM objects" + where + " ORDER BY external_key LIMIT ? OFFSET ?",
                params + [max(1, min(limit, 200)), max(0, offset)],
            ).fetchall()
        return [_row_to_item(row) for row in rows], int(total)

    def counts(self, run_id: str | None = None) -> dict[str, int]:
        clauses = ["deleted_at IS NULL"]
        params: list[Any] = []
        if run_id:
            clauses.append("run_id = ?")
            params.append(run_id)
        where = " WHERE " + " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind, COUNT(*) AS n FROM objects" + where + " GROUP BY kind", params
            ).fetchall()
        return {row["kind"]: int(row["n"]) for row in rows}

    # -- writes ------------------------------------------------------------
    def insert(
        self,
        kind: str,
        body: dict[str, Any],
        external_key: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        if kind not in KIND_SPECS:
            raise SchemaError(f"unknown kind {kind!r}")
        body = dict(body or {})
        external_key = external_key or body.get("external_key")
        run_id = run_id or body.get("run_id") or None
        if not isinstance(external_key, str) or not external_key:
            raise SchemaError("external_key is required", {"external_key": "is required"})
        if run_id is not None and not isinstance(run_id, str):
            raise SchemaError("run_id must be a string", {"run_id": "must be a string"})
        body.pop("external_key", None)
        body.pop("run_id", None)

        payload = _validate(kind, body)
        org_id = payload.get("org_id")
        site_id = payload.get("site_id")

        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM objects WHERE external_key = ?", (external_key,)
            ).fetchone()
            if existing is not None:
                raise Conflict(
                    "external_key %s already exists" % external_key,
                    code="DUPLICATE_EXTERNAL_KEY",
                )
            self._check_refs(kind, payload, org_id)
            self._check_unique(kind, payload)
            object_id = uuid.uuid4().hex
            now = _now()
            if kind == "organization":
                org_id = object_id
            code = None
            for candidate in _CODE_FIELDS:
                if isinstance(payload.get(candidate), str):
                    code = payload[candidate]
                    break
            self._conn.execute(
                "INSERT INTO objects (id, kind, external_key, run_id, org_id, site_id, code,"
                " payload, created_at, updated_at, deleted_at) VALUES (?,?,?,?,?,?,?,?,?,?,NULL)",
                (
                    object_id,
                    kind,
                    external_key,
                    run_id,
                    org_id,
                    site_id,
                    code,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    now,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM objects WHERE id = ?", (object_id,)).fetchone()
        return _row_to_item(row)

    def soft_delete(self, kind: str, object_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM objects WHERE id = ? AND kind = ?", (object_id, kind)
            ).fetchone()
            if row is None:
                raise NotFound(f"{kind} {object_id} does not exist")
            if row["deleted_at"]:
                return _row_to_item(row)
            for child_kind, field in DEPENDENTS.get(kind, ()):
                hit = self._conn.execute(
                    "SELECT COUNT(*) FROM objects WHERE kind = ? AND deleted_at IS NULL"
                    " AND json_extract(payload, '$.%s') = ?" % field,
                    (child_kind, object_id),
                ).fetchone()[0]
                if hit:
                    raise Conflict(
                        "cannot delete %s %s: %d live %s still reference it"
                        % (kind, object_id, hit, child_kind),
                        code="REFERENCED_BY_LIVE_CHILDREN",
                    )
            now = _now()
            self._conn.execute(
                "UPDATE objects SET deleted_at = ?, updated_at = ? WHERE id = ?",
                (now, now, object_id),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM objects WHERE id = ?", (object_id,)).fetchone()
        return _row_to_item(row)

    def activate(self, kind: str, object_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM objects WHERE id = ? AND kind = ?", (object_id, kind)
            ).fetchone()
            if row is None:
                raise NotFound(f"{kind} {object_id} does not exist")
            payload = json.loads(row["payload"])
            payload["status"] = "active"
            now = _now()
            previous = self._conn.execute(
                "SELECT id FROM objects WHERE kind = ? AND org_id IS ? AND id != ?"
                " AND deleted_at IS NULL",
                (kind, row["org_id"], object_id),
            ).fetchall()
            for other in previous:
                other_row = self._conn.execute(
                    "SELECT payload FROM objects WHERE id = ?", (other["id"],)
                ).fetchone()
                other_payload = json.loads(other_row["payload"])
                if other_payload.get("status") == "active":
                    other_payload["status"] = "retired"
                    self._conn.execute(
                        "UPDATE objects SET payload = ?, updated_at = ? WHERE id = ?",
                        (
                            json.dumps(other_payload, ensure_ascii=False, sort_keys=True),
                            now,
                            other["id"],
                        ),
                    )
            self._conn.execute(
                "UPDATE objects SET payload = ?, updated_at = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True), now, object_id),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM objects WHERE id = ?", (object_id,)).fetchone()
        return _row_to_item(row)

    def purge(self, run_id: str) -> dict[str, dict[str, int]]:
        """Hard delete every soft-deleted object of one batch.

        Live rows are never touched: they are reported back so cleanup.py can
        surface the exact blockers instead of silently dropping data.
        """
        if not run_id:
            raise SchemaError("run_id is required", {"run_id": "is required"})
        with self._lock:
            purged_rows = self._conn.execute(
                "SELECT kind, COUNT(*) AS n FROM objects WHERE run_id = ? AND deleted_at IS NOT NULL"
                " GROUP BY kind",
                (run_id,),
            ).fetchall()
            live_rows = self._conn.execute(
                "SELECT kind, COUNT(*) AS n FROM objects WHERE run_id = ? AND deleted_at IS NULL"
                " GROUP BY kind",
                (run_id,),
            ).fetchall()
            self._conn.execute(
                "DELETE FROM objects WHERE run_id = ? AND deleted_at IS NOT NULL", (run_id,)
            )
            self._conn.commit()
        return {
            "purged": {row["kind"]: int(row["n"]) for row in purged_rows},
            "live_remaining": {row["kind"]: int(row["n"]) for row in live_rows},
        }

    # -- request log -------------------------------------------------------
    def record_request(
        self, method: str, path: str, status: int, idempotency_key: str | None = None
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO requests (ts, method, path, status, idempotency_key)"
                " VALUES (?,?,?,?,?)",
                (_now(), method, path, status, idempotency_key),
            )
            self._conn.commit()

    def request_log(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM requests ORDER BY id DESC LIMIT ?", (max(1, limit),)
            ).fetchall()
        return [dict(row) for row in rows]

    def request_counts(self) -> dict[str, int]:
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
            writes = self._conn.execute(
                "SELECT COUNT(*) FROM requests WHERE method IN ('POST','PUT','PATCH','DELETE')"
            ).fetchone()[0]
        return {"total": int(total), "writes": int(writes)}

    # -- internals ---------------------------------------------------------
    def _check_refs(self, kind: str, payload: dict[str, Any], org_id: str | None) -> None:
        spec = KIND_SPECS[kind]
        problems: dict[str, str] = {}
        for field_name, target in spec.refs.items():
            value = payload.get(field_name)
            if not value:
                continue
            target_kind = target[1:] if target.startswith("!") else target
            row = self._conn.execute(
                "SELECT * FROM objects WHERE id = ? AND kind = ? AND deleted_at IS NULL",
                (value, target_kind),
            ).fetchone()
            if row is None:
                problems[field_name] = f"reference {value} does not resolve to a live {target_kind}"
                continue
            if target_kind != "organization" and org_id and row["org_id"] and row["org_id"] != org_id:
                problems[field_name] = f"reference {value} belongs to another organization"
        if problems:
            raise SchemaError("payload failed reference checks", problems)

    def _check_unique(self, kind: str, payload: dict[str, Any]) -> None:
        # business keys are unique inside an organization, not across tenants: two
        # independent seed batches (different orgs) must be able to reuse codes
        spec = KIND_SPECS[kind]
        scope_sql, scope_params = self._unique_scope(kind, payload)
        problems: dict[str, str] = {}
        for fields in spec.unique:
            value = ", ".join(str(payload.get(name)) for name in fields)
            where = " AND ".join("json_extract(payload, '$.%s') = ?" % name for name in fields)
            params = [payload.get(name) for name in fields]
            hit = self._conn.execute(
                "SELECT COUNT(*) FROM objects WHERE kind = ? AND deleted_at IS NULL AND "
                + where
                + scope_sql,
                [kind] + params + scope_params,
            ).fetchone()[0]
            if hit:
                problems["+".join(fields)] = "already used by another live object (%s)" % value
        for fields in spec.unique_true:
            gate = fields[-1]
            if payload.get(gate) is not True:
                continue
            where = " AND ".join("json_extract(payload, '$.%s') = ?" % name for name in fields)
            params = [payload.get(name) for name in fields]
            hit = self._conn.execute(
                "SELECT COUNT(*) FROM objects WHERE kind = ? AND deleted_at IS NULL AND "
                + where
                + scope_sql,
                [kind] + params + scope_params,
            ).fetchone()[0]
            if hit:
                problems["+".join(fields)] = "already set on another live object"
        if problems:
            raise SchemaError("payload failed uniqueness checks", problems)

    @staticmethod
    def _unique_scope(kind: str, payload: dict[str, Any]) -> tuple[str, list[Any]]:
        """Uniqueness is per tenant (and per site when the object belongs to one).

        Organizations are their own tenant root, so their own code stays global.
        """
        if kind == "organization":
            return "", []
        sql = ""
        params: list[Any] = []
        org_id = payload.get("org_id")
        if org_id:
            sql += " AND org_id IS ?"
            params.append(org_id)
        site_id = payload.get("site_id")
        if site_id:
            sql += " AND site_id IS ?"
            params.append(site_id)
        return sql, params


def _validate(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    from .schema import validate

    return validate(kind, payload)


def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
    item = json.loads(row["payload"])
    item.update(
        {
            "id": row["id"],
            "kind": row["kind"],
            "external_key": row["external_key"],
            "run_id": row["run_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "deleted_at": row["deleted_at"],
        }
    )
    return item
