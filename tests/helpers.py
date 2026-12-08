"""Shared test fixtures: an in-process stub backend plus CLI runners.

Every test that needs HTTP starts a real ThreadingHTTPServer on an ephemeral
port backed by a throwaway SQLite file. The seed and cleanup CLIs are exercised
through their main() entry point, so exit codes, output and HTTP behaviour are
all covered; two tests additionally spawn the script as a subprocess to prove
the __main__ path and the production guard in a fresh interpreter.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from e2e.mock.app import make_server  # noqa: E402

TOKEN = "e2e-stub-token"
_RESULT_RE = re.compile(r"result: PASS \(created=(\d+) skipped=(\d+) failed=(\d+)\)")


@dataclass
class CliResult:
    code: int
    output: str

    def created(self) -> int:
        return int(_RESULT_RE.search(self.output).group(1))

    def skipped(self) -> int:
        return int(_RESULT_RE.search(self.output).group(2))

    def failed(self) -> int:
        return int(_RESULT_RE.search(self.output).group(3))


class StubCase(unittest.TestCase):
    """A test case with a private stub backend and helpers to call the CLIs."""

    token = TOKEN

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.db_path = str(Path(self._tmpdir.name) / "stub.sqlite3")
        self.server = make_server(self.db_path, token=self.token)
        self._thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self._thread.start()
        host, port = self.server.server_address[:2]
        self.api_base = "http://%s:%d" % (host, port)
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        self.server.shutdown()
        self._thread.join(timeout=5)
        self.server.server_close()
        self.server.store.close()

    # -- stub introspection -------------------------------------------------
    def api(self, path, params=None, method="GET", body=None):
        url = self.api_base + path
        if params:
            query = urllib.parse.urlencode(
                {key: value for key, value in params.items() if value is not None},
                quote_via=urllib.parse.quote,
            )
            if query:
                url = url + "?" + query
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            raw = response.read()
        return json.loads(raw.decode("utf-8")) if raw else None

    def requests(self, limit: int = 500):
        return self.api("/api/v1/_test/requests", {"limit": limit})["items"]

    def request_counts(self):
        return self.api("/api/v1/_test/requests", {"limit": 1})["counts"]

    def batch_total(self, run_id: str, include_deleted: bool = True) -> int:
        response = self.api(
            "/api/v1/_test/objects",
            {
                "run_id": run_id,
                "include_deleted": "1" if include_deleted else "0",
                "limit": 1,
            },
        )
        return int(response["total"])

    def batch_counts(self, run_id: str) -> dict:
        return self.api("/api/v1/_test/stats", {"run_id": run_id})["counts"]

    def batch_keys(self, run_id: str, include_deleted: bool = True):
        # the API pages at 200 objects, so the helper walks every page
        keys: list[str] = []
        offset = 0
        while True:
            response = self.api(
                "/api/v1/_test/objects",
                {
                    "run_id": run_id,
                    "include_deleted": "1" if include_deleted else "0",
                    "limit": 200,
                    "offset": offset,
                },
            )
            items = response["items"]
            keys.extend(item["external_key"] for item in items)
            offset += len(items)
            if not items or offset >= int(response["total"]):
                return sorted(keys)

    # -- CLI runners --------------------------------------------------------
    def run_seed(self, *args, env=None) -> CliResult:
        return self._run_cli("e2e.tools.seed", args, env)

    def run_cleanup(self, *args, env=None) -> CliResult:
        return self._run_cli("e2e.tools.cleanup", args, env)

    def _run_cli(self, module_name: str, args, env) -> CliResult:
        module = importlib.import_module(module_name)
        stdout, stderr = io.StringIO(), io.StringIO()
        previous = {}
        settings = dict(env or {})
        settings.setdefault("E2E_ENV", "test")
        for key, value in settings.items():
            previous[key] = os.environ.get(key)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = module.main(
                    ["--api-base", self.api_base, "--token", self.token, *args]
                )
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        return CliResult(code, stdout.getvalue() + stderr.getvalue())

    def run_script(self, script: str, *args, env=None):
        """Run e2e/tools/<script> as a subprocess: proves the __main__ path."""
        environment = dict(os.environ)
        environment.update(
            {
                "E2E_API_BASE": self.api_base,
                "E2E_API_TOKEN": self.token,
                "E2E_ENV": "test",
            }
        )
        environment.update(env or {})
        completed = subprocess.run(
            [sys.executable, str(REPO_ROOT / "e2e" / "tools" / script), *args],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            env=environment,
            timeout=300,
        )
        return completed.returncode, completed.stdout + completed.stderr
