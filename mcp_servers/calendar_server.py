"""
Google Calendar FastMCP Server — Exposes 4-step follow-up schedule creation over MCP stdio.
Run via: python -m mcp_servers.calendar_server
"""

from __future__ import annotations

import asyncio
from typing import Any

from mcp.types import ToolAnnotations

from mcp_servers.factory import create_mcp_server
from tools.calendar_tools import (
    create_followup_schedule as _create_followup_schedule,
)

mcp = create_mcp_server(
    name="dealpilot-calendar-mcp",
    instructions="MCP server for scheduling 4-step Google Calendar sales follow-up cadences.",
)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True))
async def create_followup_schedule(
    lead_name: str,
    email_subject: str,
    deal_value: float,
    sdr_timezone: str = "Asia/Bangkok",
    idempotency_prefix: str | None = None,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """
    Schedule the 4-step follow-up cadence (Day 0, Day 3, Day 7, Day 14) for a prospect lead.

    Args:
        lead_name: Prospect contact name.
        email_subject: Subject line of the Day 0 email draft.
        deal_value: Expected deal value in USD.
        sdr_timezone: IANA timezone name for the SDR (default: Asia/Bangkok).
        idempotency_prefix: Optional idempotency key prefix for deterministic event IDs.
        dry_run: If True, returns dry-run preview events without mutating Calendar.

    Returns:
        List of 4 created (or dry-run) calendar event dictionaries.
    """
    return await asyncio.to_thread(
        _create_followup_schedule,
        lead_name=lead_name,
        email_subject=email_subject,
        deal_value=deal_value,
        sdr_timezone=sdr_timezone,
        idempotency_prefix=idempotency_prefix,
        dry_run=dry_run,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
