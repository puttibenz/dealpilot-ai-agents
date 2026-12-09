"""
Web Search FastMCP Server — Exposes live company news search (Tavily / DuckDuckGo ddgs)
and pain-point analysis over MCP stdio using non-blocking async execution.
Run via: python -m mcp_servers.web_search_server
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from mcp_servers.factory import create_mcp_server
from models.data_models import CompanyResearch
from tools.search_tools import (
    extract_pain_points,
    generate_talking_points,
    research_company_profile,
    search_company_news_with_sources,
)

mcp = create_mcp_server(
    name="dealpilot-web-search-mcp",
    instructions="MCP server for live company news search (Tavily/DuckDuckGo ddgs) with mock fallback.",
)


@mcp.tool()
async def search_company_news(company: str) -> Dict[str, Any]:
    """
    Search for recent news and verifiable sources for a prospect company.

    Args:
        company: Company name to search.

    Returns:
        Dictionary containing company, recent_news (max 3), sources, and search_mode.
    """
    return await asyncio.to_thread(search_company_news_with_sources, company)


@mcp.tool()
def extract_company_pain_points(news: List[str]) -> List[str]:
    """
    Extract business pain points inferred from recent company news.

    Args:
        news: List of recent news headlines.

    Returns:
        List of concise business pain points.
    """
    return extract_pain_points(news)


@mcp.tool()
def build_talking_points(
    company: str, news: List[str], pain_points: List[str], sources: List[str]
) -> List[str]:
    """
    Generate SDR conversation starters grounded in research findings.
    """
    research_obj = CompanyResearch(
        company=company,
        recent_news=news,
        pain_points=pain_points,
        talking_points=[],
        sources=sources,
    )
    return generate_talking_points(research_obj)


@mcp.tool()
async def research_company(company: str) -> Dict[str, Any]:
    """
    Perform complete company intelligence research (live news, pain points, talking points, sources).

    Args:
        company: Target company name.

    Returns:
        Structured dictionary with company, recent_news, pain_points, talking_points, sources, search_mode.
    """
    return await asyncio.to_thread(research_company_profile, company)


if __name__ == "__main__":
    mcp.run(transport="stdio")
