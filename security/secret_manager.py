"""
Security Module — Fail-Closed Google Cloud Secret Manager Wrapper.
Provides strict identifier validation, thread-safe singleton client pooling,
TTL caching, explicit RPC timeouts, and fail-closed production behavior.
"""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Any

_SECRET_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,255}$")
_VERSION_RE = re.compile(r"^(latest|[0-9]+)$")
_PROJECT_ID_RE = re.compile(r"^[a-zA-Z0-9.:_-]{1,255}$")

_CACHE_TTL_SECONDS = 300
_RPC_TIMEOUT_SECONDS = 5.0

_CLIENT_LOCK = threading.Lock()
_CLIENT: Any = None

_CACHE_LOCK = threading.Lock()
_SECRET_CACHE: dict[tuple[str, str, str], tuple[float, str]] = {}


class SecretManagerError(RuntimeError):
    """Raised when Google Cloud Secret Manager is enabled and secret retrieval fails."""


def clear_secret_cache() -> None:
    """Clear the in-memory secret TTL cache and reset the pooled client singleton."""
    global _CLIENT
    with _CACHE_LOCK:
        _SECRET_CACHE.clear()
    with _CLIENT_LOCK:
        _CLIENT = None


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _validate_secret_args(secret_id: str, version: str) -> None:
    if not isinstance(secret_id, str) or not _SECRET_ID_RE.fullmatch(secret_id):
        raise ValueError("Invalid secret_id: must match ^[a-zA-Z0-9_-]{1,255}$")
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        raise ValueError("Invalid secret version: must match ^(latest|[0-9]+)$")


def _get_secret_manager_client() -> Any:
    """Return a thread-safe singleton SecretManagerServiceClient."""
    global _CLIENT
    if _CLIENT is not None:
        return _CLIENT

    with _CLIENT_LOCK:
        if _CLIENT is not None:
            return _CLIENT
        try:
            from google.cloud import secretmanager
        except ImportError as exc:
            raise SecretManagerError(
                "google-cloud-secret-manager package is not installed; cannot fetch secrets when USE_SECRET_MANAGER=true."
            ) from exc

        try:
            _CLIENT = secretmanager.SecretManagerServiceClient()
        except Exception as exc:
            raise SecretManagerError(
                f"Failed to initialize SecretManagerServiceClient: {type(exc).__name__}"
            ) from exc
        return _CLIENT


def get_secret(
    secret_id: str,
    *,
    version: str = "latest",
    use_secret_manager: bool | None = None,
    project_id: str | None = None,
) -> str:
    """
    Retrieve a secret from Google Cloud Secret Manager or local environment variables.

    When USE_SECRET_MANAGER is enabled (via env var or `use_secret_manager=True`),
    this function FAILS CLOSED: it raises SecretManagerError if GOOGLE_CLOUD_PROJECT
    is missing, the client library is unavailable, or the GCP RPC fails. It never
    swallows errors or falls back to environment variables.

    When USE_SECRET_MANAGER is disabled, it reads `os.getenv(secret_id.upper().replace("-", "_"), "")`.
    """
    _validate_secret_args(secret_id, version)

    use_sm = (
        use_secret_manager
        if use_secret_manager is not None
        else _parse_bool_env("USE_SECRET_MANAGER", default=False)
    )

    if not use_sm:
        env_key = secret_id.upper().replace("-", "_")
        return os.getenv(env_key, "")

    resolved_project = (
        project_id if project_id is not None else os.getenv("GOOGLE_CLOUD_PROJECT", "")
    ).strip()
    if not resolved_project:
        raise SecretManagerError("GOOGLE_CLOUD_PROJECT must be set when USE_SECRET_MANAGER=true.")
    if not _PROJECT_ID_RE.fullmatch(resolved_project):
        raise SecretManagerError("GOOGLE_CLOUD_PROJECT contains invalid characters.")

    cache_key = (resolved_project, secret_id, version)
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _SECRET_CACHE.get(cache_key)
        if cached is not None:
            cached_at, cached_value = cached
            if (now - cached_at) < _CACHE_TTL_SECONDS:
                return cached_value
            del _SECRET_CACHE[cache_key]

    client = _get_secret_manager_client()
    resource_name = f"projects/{resolved_project}/secrets/{secret_id}/versions/{version}"
    try:
        response = client.access_secret_version(
            request={"name": resource_name},
            timeout=_RPC_TIMEOUT_SECONDS,
        )
        secret_value = str(response.payload.data.decode("utf-8"))
    except SecretManagerError:
        raise
    except Exception as exc:
        raise SecretManagerError(
            f"Failed to access secret '{secret_id}' (version='{version}') "
            f"in project '{resolved_project}': {type(exc).__name__}"
        ) from exc

    with _CACHE_LOCK:
        _SECRET_CACHE[cache_key] = (time.monotonic(), secret_value)

    return secret_value


__all__ = [
    "SecretManagerError",
    "_CACHE_TTL_SECONDS",
    "clear_secret_cache",
    "get_secret",
]
