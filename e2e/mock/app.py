"""Reference stub backend: HTTP surface used by seed.py and cleanup.py.

Two families of routes:

  business  /api/v1/{crm,iam,space,resources,sales,knowledge,pricing,tags}...
            create / list / read / soft delete, with the validation rules in
            e2e.mock.schema and the uniqueness rules in e2e.mock.store

  test      /api/v1/_test/...
            health, request log, batch (run_id) listing and the hard purge that
            only the test environment exposes; everything here is guarded by
            the same bearer token and documented as test-only

This module is a stub for the sibling tickets (S2-CRM, S2-IAM, S2-SPACE): the
seed tooling talks to it through plain HTTP, which is the seam where a real
deployment plugs in.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..lib.endpoints import KIND_PATHS
from .schema import KIND_SPECS, SchemaError
from .store import Conflict, NotFound, Store

__all__ = ["make_server", "StubServer"]

VERSION = "1.0.0"
_ADMIN_RE = re.compile(
    r"^/api/v1/_admin/(pricing/rule-sets|tags/dictionaries)/([0-9a-f]+)/activate$"
)
_ADMIN_KIND = {"pricing/rule-sets": "price_rule_set", "tags/dictionaries": "tag_dictionary"}
_ROUTE_TABLE: dict[str, str] = {path: kind for kind, path in KIND_PATHS.items()}


class ApiError(Exception):
    def __init__(
        self, status: int, code: str, message: str, fields: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.fields = fields or {}

    def body(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.fields:
            error["fields"] = self.fields
        return {"error": error}


class StubServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that owns the store and the bearer token."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], store: Store, token: str) -> None:
        self.store = store
        self.token = token
        self.started_at = None
        self._lock = threading.Lock()
        super().__init__(address, _Handler)

    @property
    def base_url(self) -> str:
        host, port = self.server_address[0], self.server_address[1]
        return f"http://{host}:{port}"


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "e2e-stub/" + VERSION
    sys_version = ""

    # -- plumbing ----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def log_message(self, fmt: str, *args: Any) -> None:  # keep test output clean
        return

    def _dispatch(self, method: str) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query, keep_blank_values=True)
        try:
            status, payload = self._route(method, path, query)
        except ApiError as exc:
            status, payload = exc.status, exc.body()
        except SchemaError as exc:
            status = 422
            payload = {
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": str(exc),
                    "fields": exc.fields,
                }
            }
        except Conflict as exc:
            status, payload = 409, exc.as_error()
        except NotFound as exc:
            status = 404
            payload = {"error": {"code": "NOT_FOUND", "message": str(exc)}}
        except Exception as exc:  # pragma: no cover - defensive
            status = 500
            payload = {
                "error": {"code": "INTERNAL_ERROR", "message": "%s: %s" % (type(exc).__name__, exc)}
            }
        self._respond(status, payload)
        self.server.store.record_request(
            method, path, status, self.headers.get("Idempotency-Key")
        )

    def _respond(self, status: int, payload: Any) -> None:
        body = b""
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.close_connection = True

    # -- routing -----------------------------------------------------------
    def _route(
        self, method: str, path: str, query: dict[str, list[str]]
    ) -> tuple[int, Any]:
        store = self.server.store
        if path == "/api/v1/_test/health" and method == "GET":
            return 200, {
                "ok": True,
                "version": VERSION,
                "counts": store.counts(),
                "requests": store.request_counts(),
            }
        self._require_auth()
        if path.startswith("/api/v1/_test/"):
            return self._route_test(method, path, query)
        if path.startswith("/api/v1/_admin/"):
            return self._route_admin(method, path)
        return self._route_business(method, path, query)

    def _require_auth(self) -> None:
        header = self.headers.get("Authorization") or ""
        expected = "Bearer " + self.server.token
        if header != expected:
            raise ApiError(401, "UNAUTHORIZED", "missing or invalid bearer token")

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "INVALID_JSON", "request body is not valid JSON: %s" % exc)
        if not isinstance(body, dict):
            raise ApiError(400, "INVALID_BODY", "request body must be a JSON object")
        return body

    def _query_int(
        self, query: dict[str, list[str]], name: str, default: int
    ) -> int:
        raw = (query.get(name) or [""])[0]
        if raw == "":
            return default
        try:
            return int(raw)
        except ValueError:
            raise ApiError(400, "INVALID_QUERY", "%s must be an integer" % name)

    @staticmethod
    def _query_str(query: dict[str, list[str]], name: str) -> str | None:
        value = (query.get(name) or [""])[0]
        return value or None

    def _route_test(
        self, method: str, path: str, query: dict[str, list[str]]
    ) -> tuple[int, Any]:
        store = self.server.store
        if path == "/api/v1/_test/objects" and method == "GET":
            limit = self._query_int(query, "limit", 100)
            offset = self._query_int(query, "offset", 0)
            include_deleted = (query.get("include_deleted") or ["0"])[0] in ("1", "true", "yes")
            items, total = store.list_objects(
                kind=self._query_str(query, "kind"),
                run_id=self._query_str(query, "run_id"),
                external_key=self._query_str(query, "external_key"),
                external_key_prefix=self._query_str(query, "external_key_prefix"),
                include_deleted=include_deleted,
                limit=limit,
                offset=offset,
            )
            return 200, {
                "items": items,
                "total": total,
                "limit": limit,
                "offset": offset,
                "include_deleted": include_deleted,
            }
        if path == "/api/v1/_test/stats" and method == "GET":
            run_id = self._query_str(query, "run_id")
            items, total = store.list_objects(
                run_id=run_id, include_deleted=False, limit=1
            )
            return 200, {"run_id": run_id, "counts": store.counts(run_id), "total": total}
        if path == "/api/v1/_test/requests" and method == "GET":
            limit = self._query_int(query, "limit", 50)
            return 200, {"items": store.request_log(limit), "counts": store.request_counts()}
        if path == "/api/v1/_test/cleanup" and method == "POST":
            body = self._read_json()
            run_id = body.get("run_id")
            if not run_id:
                raise ApiError(400, "INVALID_BODY", "run_id is required")
            result = store.purge(str(run_id))
            _, remaining = store.list_objects(
                run_id=str(run_id), include_deleted=True, limit=1
            )
            result["remaining_total"] = remaining
            return 200, result
        raise ApiError(404, "NOT_FOUND", "unknown test route %s %s" % (method, path))

    def _route_admin(self, method: str, path: str) -> tuple[int, Any]:
        match = _ADMIN_RE.match(path)
        if not match:
            raise ApiError(404, "NOT_FOUND", "unknown admin route %s" % path)
        if method != "POST":
            raise ApiError(405, "METHOD_NOT_ALLOWED", "activation only accepts POST")
        kind = _ADMIN_KIND[match.group(1)]
        item = self.server.store.activate(kind, match.group(2))
        return 200, {"item": item, "activated": True, "via": "admin"}

    def _route_business(
        self, method: str, path: str, query: dict[str, list[str]]
    ) -> tuple[int, Any]:
        store = self.server.store
        kind = _ROUTE_TABLE.get(path)
        if kind is not None:
            if method == "POST":
                body = self._read_json()
                return 201, store.insert(kind, body)
            if method == "GET":
                limit = self._query_int(query, "limit", 50)
                offset = self._query_int(query, "offset", 0)
                include_deleted = (query.get("include_deleted") or ["0"])[0] in (
                    "1",
                    "true",
                    "yes",
                )
                items, total = store.list_objects(
                    kind=kind,
                    run_id=self._query_str(query, "run_id"),
                    external_key=self._query_str(query, "external_key"),
                    external_key_prefix=self._query_str(query, "external_key_prefix"),
                    include_deleted=include_deleted,
                    limit=limit,
                    offset=offset,
                )
                return 200, {
                    "items": items,
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                }
            raise ApiError(405, "METHOD_NOT_ALLOWED", "%s is not allowed on %s" % (method, path))

        head, _, tail = path.rpartition("/")
        kind = _ROUTE_TABLE.get(head)
        if kind is not None and tail:
            if method == "GET":
                return 200, store.get(kind, tail)
            if method == "DELETE":
                return 200, store.soft_delete(kind, tail)
            raise ApiError(405, "METHOD_NOT_ALLOWED", "%s is not allowed on %s" % (method, path))
        raise ApiError(404, "NOT_FOUND", "no route for %s %s" % (method, path))


def make_server(
    db_path: str,
    token: str = "e2e-stub-token",
    host: str = "127.0.0.1",
    port: int = 0,
) -> StubServer:
    """Create (but do not start) a stub server bound to an ephemeral port."""
    store = Store(db_path)
    server = StubServer((host, port), store, token)
    return server


def serve_forever(server: StubServer) -> None:  # pragma: no cover - CLI helper
    try:
        server.serve_forever()
    finally:
        server.server_close()
        server.store.close()
