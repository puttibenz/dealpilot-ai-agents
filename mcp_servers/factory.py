"""
Shared FastMCP Server & Google ADK McpToolset Factory.
Enforces least-privilege per-server environment allowlists, path containment helpers,
stdio + Streamable HTTP toolset builders, and observable teardown.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable
from pathlib import Path

from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import (
    StdioConnectionParams,
    StreamableHTTPConnectionParams,
)
from mcp import StdioServerParameters

from config import PROJECT_ROOT, get_settings
from security.paths import safe_resolve_path
from utils.logging import log_warning

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # pragma: no cover - fallback for standalone fastmcp v2+
    from fastmcp import FastMCP  # type: ignore[no-redef]


BASE_SERVER_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "SYSTEMROOT",
    "PYTHONPATH",
    "PYTHONUNBUFFERED",
    "APP_ENV",
    "LOG_LEVEL",
    "LOG_JSON",
    "ENABLE_PII_MASKING",
    "ENABLE_INPUT_SANITIZATION",
)

SERVER_ENV_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "mcp_servers.crm_server": BASE_SERVER_ENV_ALLOWLIST + ("CRM_CSV_PATH",),
    "mcp_servers.web_search_server": BASE_SERVER_ENV_ALLOWLIST
    + (
        "SEARCH_MODE",
        "SEARCH_TIMEOUT_SECONDS",
        "TAVILY_API_KEY",
    ),
    "mcp_servers.calendar_server": BASE_SERVER_ENV_ALLOWLIST
    + (
        "INTEGRATION_MODE",
        "ALLOW_INTERACTIVE_OAUTH",
        "GMAIL_CREDENTIALS_PATH",
        "CALENDAR_ID",
    ),
    "mcp_servers.gmail_server": BASE_SERVER_ENV_ALLOWLIST
    + (
        "INTEGRATION_MODE",
        "ALLOW_INTERACTIVE_OAUTH",
        "GMAIL_CREDENTIALS_PATH",
        "ALLOWED_BRIEFING_DOMAINS",
        "EMERGENCY_KILL_SWITCH",
    ),
}


def resolve_data_path(
    raw_path: str | Path,
    *,
    allowed_suffixes: tuple[str, ...] | None = None,
    allowed_dir: Path | None = None,
) -> Path:
    """
    Resolve `raw_path` with strict containment inside `allowed_dir` (default: `PROJECT_ROOT / "data"`).
    Handles both `"data/file.ext"` project-relative paths and `"file.ext"` data-relative paths
    without ever allowing traversal or symlink escapes outside `allowed_dir`.
    """
    raw_str = str(raw_path) if isinstance(raw_path, Path) else raw_path
    base = (allowed_dir or (PROJECT_ROOT / "data")).resolve(strict=False)

    if not isinstance(raw_str, str) or not raw_str.strip() or "\x00" in raw_str:
        return safe_resolve_path(raw_path, base, allowed_suffixes=allowed_suffixes)

    candidate = Path(raw_str)
    if not candidate.is_absolute():
        project_candidate = (PROJECT_ROOT / candidate).resolve(strict=False)
        if project_candidate.is_relative_to(base):
            return safe_resolve_path(project_candidate, base, allowed_suffixes=allowed_suffixes)

    return safe_resolve_path(candidate, base, allowed_suffixes=allowed_suffixes)


def build_server_env(
    module_name: str,
    *,
    env_overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """
    Build a least-privilege environment dictionary for a specific stdio MCP server module.
    Never leaks unrelated secrets (such as GOOGLE_API_KEY, DATABASE_URL, or session keys).
    """
    allowlist = SERVER_ENV_ALLOWLIST.get(module_name, BASE_SERVER_ENV_ALLOWLIST)
    allowed_set = set(allowlist)

    server_env: dict[str, str] = {}
    for key in allowlist:
        val = os.environ.get(key)
        if val is not None:
            server_env[key] = val

    if module_name == "mcp_servers.web_search_server":
        try:
            tavily_val = get_settings().tavily_api_key_value
            if tavily_val:
                server_env["TAVILY_API_KEY"] = tavily_val
        except Exception as exc:
            log_warning("Could not load settings for web_search_server TAVILY_API_KEY: %s", exc)

    if env_overrides:
        for key, val in env_overrides.items():
            if key in allowed_set and val is not None:
                server_env[key] = str(val)

    server_env["PYTHONUNBUFFERED"] = "1"
    existing_pypath = server_env.get("PYTHONPATH", "").strip()
    server_env["PYTHONPATH"] = (
        f"{PROJECT_ROOT}{os.pathsep}{existing_pypath}" if existing_pypath else str(PROJECT_ROOT)
    )
    return server_env


def create_mcp_server(name: str, instructions: str | None = None) -> FastMCP:
    """
    Create a FastMCP server configured for clean stdio transport (warnings/errors to stderr only).
    """
    return FastMCP(
        name=name,
        instructions=instructions,
        log_level="WARNING",
    )


def build_stdio_toolset(
    module_name: str,
    tool_filter: list[str] | None = None,
    timeout: float = 60.0,
    *,
    env_overrides: dict[str, str] | None = None,
) -> McpToolset:
    """
    Create an ADK McpToolset connected over stdio to `python -m <module_name>`
    using a strict per-server least-privilege environment allowlist.
    """
    server_env = build_server_env(module_name, env_overrides=env_overrides)

    return McpToolset(
        connection_params=StdioConnectionParams(
            server_params=StdioServerParameters(
                command=sys.executable,
                args=["-m", module_name],
                env=server_env,
                cwd=str(PROJECT_ROOT),
            ),
            timeout=timeout,
        ),
        tool_filter=tool_filter,
    )


def build_streamable_http_toolset(
    url: str,
    bearer_token: str | None = None,
    tool_filter: list[str] | None = None,
    timeout: float = 60.0,
) -> McpToolset:
    """
    Create an ADK McpToolset connected to a remote MCP server over Streamable HTTP.
    """
    cleaned_url = url.strip()
    if not cleaned_url:
        raise ValueError("Streamable HTTP MCP server url must not be empty.")

    headers: dict[str, str] | None = None
    if bearer_token and bearer_token.strip():
        headers = {"Authorization": f"Bearer {bearer_token.strip()}"}

    return McpToolset(
        connection_params=StreamableHTTPConnectionParams(
            url=cleaned_url,
            headers=headers,
            timeout=timeout,
        ),
        tool_filter=tool_filter,
    )


async def close_toolsets(toolsets: Iterable[McpToolset]) -> None:
    """
    Gracefully close all McpToolset sessions and terminate child stdio MCP processes,
    logging any teardown warnings instead of suppressing errors silently.
    """
    for toolset in toolsets:
        if toolset is None:
            continue
        try:
            await toolset.close()
        except Exception as exc:
            log_warning(
                "Error closing MCP toolset (%s): %s",
                type(toolset).__name__,
                exc,
            )


__all__ = [
    "BASE_SERVER_ENV_ALLOWLIST",
    "PROJECT_ROOT",
    "SERVER_ENV_ALLOWLIST",
    "build_server_env",
    "build_stdio_toolset",
    "build_streamable_http_toolset",
    "close_toolsets",
    "create_mcp_server",
    "resolve_data_path",
]
