"""Configuration and environment guards shared by seed.py and cleanup.py.

All settings come from the environment (12-factor style), and every value can
be overridden by a command line flag. Two guards run before any HTTP call is
constructed:

  * E2E_ENV=prod (or production/live) aborts with exit code 3, so a mistyped
    variable can never delete or duplicate production rows;
  * an unknown environment aborts with exit code 2 unless --allow-env is given,
    because the cleanup path relies on a test-environment-only hard purge.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

__all__ = [
    "EXIT_OK",
    "EXIT_FAILED",
    "EXIT_CONFIG",
    "EXIT_UNSAFE",
    "EXIT_PREREQ",
    "Config",
    "ConfigError",
    "UnsafeTarget",
    "resolve_environment",
    "load_config",
    "describe_target",
]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2
EXIT_UNSAFE = 3
EXIT_PREREQ = 4

PRODUCTION_NAMES = frozenset({"prod", "production", "live", "prd"})
SAFE_NAMES = frozenset({"test", "testing", "staging", "stage", "local", "dev"})
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost", "0.0.0.0"})


class ConfigError(RuntimeError):
    """Bad or missing configuration: exit code 2."""


class UnsafeTarget(RuntimeError):
    """The command was pointed at production: exit code 3, nothing is sent."""


@dataclass(frozen=True)
class Config:
    api_base: str
    token: str
    environment: str
    timeout: float
    retries: int
    insecure: bool = False
    display_base: str = ""
    warning: str | None = None

    def path_for(self, path: str) -> str:
        return self.api_base.rstrip("/") + path


def resolve_environment(raw: str | None, allow_env: str | None = None) -> tuple[str, str | None]:
    """Return (environment, warning). Raises UnsafeTarget / ConfigError."""
    if allow_env is not None:
        # an explicit --allow-env names an environment this build does not know (qa, perf,
        # review-01...) and takes responsibility for it; production is still refused
        forced = allow_env.strip().lower()
        if forced in PRODUCTION_NAMES:
            raise UnsafeTarget(
                "refusing to run: --allow-env=%r looks like production; this tooling writes "
                "and permanently deletes test data and never runs against prod" % forced
            )
        if not forced:
            raise ConfigError("--allow-env needs an environment name")
        return forced, "environment %r forced by --allow-env" % forced
    value = (raw or "").strip().lower()
    if value in PRODUCTION_NAMES:
        raise UnsafeTarget(
            "refusing to run: E2E_ENV=%r looks like production; this tooling writes and "
            "permanently deletes test data and never runs against prod" % value
        )
    if not value:
        return "test", "E2E_ENV is not set; assuming 'test' (set E2E_ENV explicitly in CI)"
    if value not in SAFE_NAMES:
        raise ConfigError(
            "unknown E2E_ENV %r; expected one of: %s (pass --allow-env only if you are sure "
            "this environment tolerates test writes and a hard purge)"
            % (value, ", ".join(sorted(SAFE_NAMES)))
        )
    return value, None


def load_config(
    api_base: str | None,
    token: str | None,
    environment: str | None,
    allow_env: str | None = None,
    timeout: float | None = None,
    retries: int | None = None,
    insecure: bool = False,
) -> Config:
    raw_base = api_base or os.environ.get("E2E_API_BASE") or ""
    if not raw_base.strip():
        raise ConfigError(
            "the API base URL is required: set E2E_API_BASE or pass --api-base"
        )
    base = raw_base.strip().rstrip("/")
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigError("API base URL must look like http(s)://host:port, got %r" % raw_base)
    if parts.path not in ("", "/"):
        raise ConfigError(
            "API base URL must not contain a path (got %r); endpoints already start with /api/v1"
            % raw_base
        )

    raw_token = token if token is not None else os.environ.get("E2E_API_TOKEN")
    if raw_token is not None and not raw_token.strip():
        raise ConfigError("E2E_API_TOKEN is empty; unset it to use an anonymous stub or provide a value")
    token_value = (raw_token or "").strip()

    raw_env = environment if environment is not None else os.environ.get("E2E_ENV")
    env_value, warning = resolve_environment(raw_env, allow_env)

    resolved_timeout = float(
        timeout if timeout is not None else os.environ.get("E2E_TIMEOUT") or 10.0
    )
    if resolved_timeout <= 0:
        raise ConfigError("timeout must be positive")
    resolved_retries = int(retries if retries is not None else os.environ.get("E2E_RETRIES") or 3)
    if resolved_retries < 0:
        raise ConfigError("retries must be >= 0")

    return Config(
        api_base=base,
        token=token_value,
        environment=env_value,
        timeout=resolved_timeout,
        retries=resolved_retries,
        insecure=insecure,
        display_base=describe_target(base),
        warning=warning,
    )


def describe_target(base: str) -> str:
    """Mask loopback hosts so logs can be committed without local addresses."""
    parts = urlsplit(base)
    host = parts.hostname or ""
    shown = "loopback" if host in _LOOPBACK else host
    port = parts.port
    if port:
        return "%s://%s:%d" % (parts.scheme, shown, port)
    return "%s://%s" % (parts.scheme, shown)
