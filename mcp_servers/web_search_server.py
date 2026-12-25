"""
Web Search FastMCP Server — Exposes live company intelligence research
(Tavily / DuckDuckGo ddgs / dev mock fallback) over MCP stdio using non-blocking async execution.
Run via: python -m mcp_servers.web_search_server
"""

from __future__ import annotations

import asyncio
from typing import Any

from mcp.types import ToolAnnotations

from mcp_servers.factory import create_mcp_server
from tools.search_tools import research_company_profile

mcp = create_mcp_server(
    name="dealpilot-web-search-mcp",
    instructions="MCP server for live company news search and pain-point intelligence.",
)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def research_company(company: str) -> dict[str, Any]:
    """
    Perform complete company intelligence research (live news, pain points, talking points, sources).

    Args:
        company: Target company name.

    Returns:
        Structured dictionary with company, recent_news, pain_points, talking_points, sources, search_mode.
    """
    cleaned = str(company or "").strip()
    if not cleaned:
        raise ValueError("company must not be empty.")
    return await asyncio.to_thread(research_company_profile, cleaned)


if __name__ == "__main__":
    mcp.run(transport="stdio")
