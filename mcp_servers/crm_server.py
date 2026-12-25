"""
CRM FastMCP Server — Exposes pruned, path-contained CRM CSV ingestion and lead scoring over MCP stdio.
Run via: python -m mcp_servers.crm_server
"""

from __future__ import annotations

import asyncio
from typing import Any

from mcp.types import ToolAnnotations

from mcp_servers.factory import PROJECT_ROOT, create_mcp_server, resolve_data_path
from tools.crm_tools import (
    fetch_leads_from_csv,
    rank_leads,
    ranked_lead_to_dict,
)

mcp = create_mcp_server(
    name="dealpilot-crm-mcp",
    instructions=(
        "MCP server for path-contained CRM CSV ingestion, prompt-injection sanitization, "
        "suppression filtering, and deterministic lead priority ranking."
    ),
)


def _fetch_and_rank_sync(filepath: str, top_n: int) -> list[dict[str, Any]]:
    if isinstance(top_n, bool) or top_n < 1:
        raise ValueError(f"top_n must be >= 1 (got {top_n!r}).")

    data_dir = PROJECT_ROOT / "data"
    resolved_csv = resolve_data_path(
        filepath,
        allowed_dir=data_dir,
        allowed_suffixes=(".csv",),
    )
    leads = fetch_leads_from_csv(resolved_csv, allowed_dir=data_dir)
    ranked_objects = rank_leads(leads, top_n=top_n)
    return [ranked_lead_to_dict(item) for item in ranked_objects]


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def fetch_and_rank_leads(
    filepath: str = "data/mock_crm.csv",
    top_n: int = 5,
) -> list[dict[str, Any]]:
    """
    Fetch sanitized CRM leads from a CSV inside `data/` and rank the top_n leads in a single call.

    Args:
        filepath: Path to the CRM leads CSV file (contained within `data/`, `.csv` suffix only).
        top_n: Number of top leads to return (must be >= 1, default: 5).

    Returns:
        List of ranked lead dictionaries sorted by descending priority score.
    """
    return await asyncio.to_thread(_fetch_and_rank_sync, filepath, top_n)


if __name__ == "__main__":
    mcp.run(transport="stdio")
