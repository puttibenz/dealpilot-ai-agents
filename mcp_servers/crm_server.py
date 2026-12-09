"""
CRM FastMCP Server — Exposes CRM CSV fetching, sanitization, and lead scoring over MCP stdio.
Run via: python -m mcp_servers.crm_server
"""

from __future__ import annotations

from typing import List

from mcp_servers.factory import create_mcp_server
from tools.crm_tools import (
    dict_to_lead,
    fetch_leads_from_csv,
    lead_to_dict,
    rank_leads,
    ranked_lead_to_dict,
)

mcp = create_mcp_server(
    name="dealpilot-crm-mcp",
    instructions="MCP server for CRM CSV ingestion, prompt-injection sanitization, and lead win-probability ranking.",
)


@mcp.tool()
def fetch_leads(filepath: str = "data/mock_crm.csv") -> List[dict]:
    """
    Fetch and sanitize all CRM leads from a CSV file.

    Args:
        filepath: Path to the CRM leads CSV file.

    Returns:
        List of sanitized lead dictionaries.
    """
    leads = fetch_leads_from_csv(filepath)
    return [lead_to_dict(lead) for lead in leads]


@mcp.tool()
def rank_crm_leads(leads: List[dict], top_n: int = 5) -> List[dict]:
    """
    Score and rank a list of leads by closing probability.

    Args:
        leads: List of lead dictionaries from fetch_leads.
        top_n: Maximum number of top-ranked leads to return.

    Returns:
        List of ranked lead dictionaries sorted by descending score.
    """
    lead_objects = [dict_to_lead(item) for item in leads]
    ranked_objects = rank_leads(lead_objects, top_n=top_n)
    return [ranked_lead_to_dict(item) for item in ranked_objects]


@mcp.tool()
def fetch_and_rank_leads(
    filepath: str = "data/mock_crm.csv", top_n: int = 5
) -> List[dict]:
    """
    Fetch sanitized CRM leads from CSV and rank the top_n leads in a single MCP call.

    Args:
        filepath: Path to the CRM leads CSV file.
        top_n: Number of top leads to return (default: 5).

    Returns:
        List of ranked lead dictionaries sorted by descending score.
    """
    leads = fetch_leads_from_csv(filepath)
    ranked_objects = rank_leads(leads, top_n=top_n)
    return [ranked_lead_to_dict(item) for item in ranked_objects]


if __name__ == "__main__":
    mcp.run(transport="stdio")
