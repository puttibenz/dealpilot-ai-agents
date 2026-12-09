"""
Shared FastMCP Server & Google ADK McpToolset Factory.
Provides stdio MCP server initialization and clean lifecycle management.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Iterable, Optional

from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import StdioConnectionParams
from mcp import StdioServerParameters

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # pragma: no cover - fallback for standalone fastmcp v2+
    from fastmcp import FastMCP  # type: ignore[no-redef]

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def create_mcp_server(name: str, instructions: Optional[str] = None) -> FastMCP:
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
    tool_filter: Optional[list[str]] = None,
    timeout: float = 60.0,
) -> McpToolset:
    """
    Create an ADK McpToolset connected over stdio to `python -m <module_name>`.
    """
    server_env = dict(os.environ)
    server_env["PYTHONUNBUFFERED"] = "1"
    existing_pypath = server_env.get("PYTHONPATH", "").strip()
    server_env["PYTHONPATH"] = (
        f"{PROJECT_ROOT}{os.pathsep}{existing_pypath}"
        if existing_pypath
        else str(PROJECT_ROOT)
    )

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


async def close_toolsets(toolsets: Iterable[McpToolset]) -> None:
    """
    Gracefully close all McpToolset sessions and terminate child stdio MCP processes.
    """
    for toolset in toolsets:
        try:
            await toolset.close()
        except Exception:
            pass
