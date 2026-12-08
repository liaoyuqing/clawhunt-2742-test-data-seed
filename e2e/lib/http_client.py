"""Minimal HTTP client with retries, idempotency keys and a request counter.

Built on urllib so the tooling has no third-party dependency. It only knows the
few verbs the tooling needs, retries 429/5xx with exponential backoff, honours
Retry-After, and records how many write attempts it actually sent, which the
production-guard test asserts on.
"""

from __future__ import annotations

import http.client
import json
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import quote, urlencode, urlsplit

__all__ = ["HttpError", "HttpClient", "Response", "Transport"]

_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class HttpError(RuntimeError):
    """A non-retryable HTTP failure (or retries exhausted)."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        code: str | None = None,
        fields: dict[str, str] | None = None,
        body: Any = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.fields = fields or {}
        self.body = body


@dataclass
class Response:
    status: int
    payload: Any
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


Transport = Callable[[str, str, dict[str, str] | None, bytes | None], tuple[int, dict[str, str], bytes]]


class _KeepAliveTransport:
    """One persistent HTTP/1.1 connection per process.

    urllib opens a socket per request, which burns an ephemeral port for every
    object: seeding 781 records then deleting them exhausts the Windows dynamic
    port range (WinError 10048). Recycling one keep-alive connection keeps a full
    scenario well inside the limit, and matches how the real gateway is used.
    """

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = timeout
        self._connection: http.client.HTTPConnection | None = None
        self._target: tuple[str, str, int] | None = None

    def __call__(
        self, method: str, url: str, headers: dict[str, str] | None, body: bytes | None
    ) -> tuple[int, dict[str, str], bytes]:
        for attempt in (1, 2):
            try:
                return self._send_once(method, url, headers, body)
            except (http.client.HTTPException, OSError) as exc:
                self.close()
                if attempt == 2:
                    if isinstance(exc, socket.timeout):
                        raise ConnectionError("request timed out") from exc
                    raise ConnectionError(str(exc) or exc.__class__.__name__) from exc
                if self._is_timeout(exc):
                    raise ConnectionError("request timed out") from exc
        raise ConnectionError("request failed")  # pragma: no cover - loop always returns

    @staticmethod
    def _is_timeout(exc: BaseException) -> bool:
        return isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()

    def _send_once(
        self, method: str, url: str, headers: dict[str, str] | None, body: bytes | None
    ) -> tuple[int, dict[str, str], bytes]:
        parts = urlsplit(url)
        target = (parts.scheme, parts.hostname or "", parts.port or 0)
        if self._connection is None or self._target != target:
            self.close()
            if parts.scheme == "https":
                self._connection = http.client.HTTPSConnection(
                    target[1], target[2], timeout=self.timeout
                )
            else:
                self._connection = http.client.HTTPConnection(
                    target[1], target[2], timeout=self.timeout
                )
            self._target = target
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        connection = self._connection
        request_headers = {key: value for key, value in (headers or {}).items()}
        request_headers.setdefault("Connection", "keep-alive")
        connection.putrequest(method, path, skip_accept_encoding=True)
        for key, value in request_headers.items():
            connection.putheader(key, value)
        if body is not None:
            connection.putheader("Content-Length", str(len(body)))
        connection.endheaders(body)
        response = connection.getresponse()
        raw = response.read()
        result = response.status, dict(response.getheaders()), raw
        if response.will_close:
            self.close()
        return result

    def close(self) -> None:
        if self._connection is not None:
            try:
                self._connection.close()
            except Exception:  # pragma: no cover - closing must never fail a run
                pass
        self._connection = None
        self._target = None


class HttpClient:
    def __init__(
        self,
        api_base: str,
        token: str = "",
        timeout: float = 10.0,
        retries: int = 3,
        backoff: float = 0.2,
        transport: Transport | None = None,
        logger: Callable[[str], None] | None = None,
        display_base: str | None = None,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self.backoff = backoff
        self.display_base = display_base or self.api_base
        self.log = logger or (lambda message: None)
        self._transport = transport if transport is not None else _KeepAliveTransport(timeout)
        self.requests_sent = 0
        self.write_attempts = 0
        self.retries_used = 0
        self.last_error: str | None = None

    # -- verbs -------------------------------------------------------------
    def get(self, path: str, params: dict[str, Any] | None = None) -> Response:
        return self.request("GET", path, params=params)

    def post(
        self,
        path: str,
        body: Any = None,
        idempotency_key: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> Response:
        headers = dict(extra_headers or {})
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return self.request("POST", path, body=body, headers=headers)

    def delete(self, path: str) -> Response:
        return self.request("DELETE", path)

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Response:
        url = self.api_base + path
        if params:
            query = urlencode({k: v for k, v in params.items() if v is not None}, quote_via=quote)
            if query:
                url = url + "?" + query

        request_headers = {"Accept": "application/json"}
        if self.token:
            request_headers["Authorization"] = "Bearer " + self.token
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json; charset=utf-8"
        if headers:
            request_headers.update(headers)

        attempt = 0
        while True:
            attempt += 1
            if method in _WRITE_METHODS:
                self.write_attempts += 1
            self.requests_sent += 1
            try:
                status, response_headers, raw = self._send(method, url, request_headers, payload)
            except ConnectionError as exc:
                self.last_error = str(exc)
                if attempt > self.retries:
                    raise HttpError(
                        "%s %s failed after %d attempts: %s" % (method, path, attempt, exc)
                    ) from exc
                self.retries_used += 1
                self._sleep(attempt, None)
                continue

            parsed = self._decode(raw)
            if status in _RETRY_STATUS and attempt <= self.retries:
                self.retries_used += 1
                self.last_error = "HTTP %d" % status
                self.log(
                    "retry %d/%d %s %s -> HTTP %d"
                    % (attempt, self.retries, method, path, status)
                )
                self._sleep(attempt, response_headers.get("Retry-After"))
                continue
            response = Response(status=status, payload=parsed, headers=response_headers)
            if not response.ok:
                self.last_error = self._describe(parsed) or ("HTTP %d" % status)
            return response

    # -- helpers -----------------------------------------------------------
    def list_all(
        self,
        path: str,
        prefix: str | None = None,
        page_size: int = 200,
        include_deleted: bool = False,
    ) -> list[dict[str, Any]]:
        """Page through a list endpoint and return every matching item."""
        items: list[dict[str, Any]] = []
        offset = 0
        while True:
            response = self.get(
                path,
                params={
                    "external_key_prefix": prefix,
                    "limit": page_size,
                    "offset": offset,
                    "include_deleted": "1" if include_deleted else None,
                },
            )
            if not response.ok:
                raise HttpError(
                    "list %s failed: %s" % (path, self._describe(response.payload)),
                    status=response.status,
                )
            page = response.payload or {}
            batch = page.get("items") or []
            items.extend(batch)
            total = int(page.get("total") or 0)
            offset += len(batch)
            if not batch or offset >= total:
                break
        return items

    def close(self) -> None:
        transport = self._transport
        closer = getattr(transport, "close", None)
        if closer is not None:
            closer()

    def _send(
        self, method: str, url: str, headers: dict[str, str], payload: bytes | None
    ) -> tuple[int, dict[str, str], bytes]:
        if self._transport is not None:
            return self._transport(method, url, headers, payload)
        return _urllib_transport(method, url, headers, payload, self.timeout)

    def _sleep(self, attempt: int, retry_after: str | None) -> None:
        delay = None
        if retry_after:
            try:
                delay = max(0.0, float(retry_after))
            except ValueError:
                delay = None
        if delay is None:
            delay = self.backoff * (2 ** (attempt - 1))
        time.sleep(min(delay, 5.0))

    @staticmethod
    def _decode(raw: bytes) -> Any:
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return raw.decode("utf-8", "replace")

    @staticmethod
    def _describe(payload: Any) -> str:
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                message = error.get("message") or error.get("code") or ""
                fields = error.get("fields")
                if fields:
                    detail = ", ".join("%s: %s" % (k, v) for k, v in sorted(fields.items()))
                    return "%s (%s)" % (message, detail)
                return str(message)
        if isinstance(payload, str):
            return payload[:200]
        return ""
