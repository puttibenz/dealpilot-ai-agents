"""
Google Calendar FastMCP Server — Exposes follow-up event scheduling over MCP stdio.
Run via: python -m mcp_servers.calendar_server
"""

from __future__ import annotations

from typing import List

from mcp_servers.factory import create_mcp_server
from tools.calendar_tools import (
    create_followup_event as _create_followup_event,
    create_followup_schedule as _create_followup_schedule,
)

mcp = create_mcp_server(
    name="dealpilot-calendar-mcp",
    instructions="MCP server for scheduling Google Calendar sales follow-ups with local mock JSON fallback.",
)


@mcp.tool()
def create_followup_event(
    lead_name: str, event_title: str, date_str: str, notes: str
) -> dict:
    """
    Schedule a single follow-up event in Google Calendar (or mock JSON fallback).

    Args:
        lead_name: Prospect contact name.
        event_title: Event summary title.
        date_str: Date in YYYY-MM-DD format.
        notes: Event description notes.
    """
    return _create_followup_event(
        lead_name=lead_name,
        event_title=event_title,
        date_str=date_str,
        notes=notes,
    )


@mcp.tool()
def create_followup_schedule(
    lead_name: str, email_subject: str, deal_value: float
) -> List[dict]:
    """
    Schedule the 4-step follow-up cadence (Day 0, Day 3, Day 7, Day 14) for a prospect lead.

    Args:
        lead_name: Prospect contact name.
        email_subject: Subject line of the Day 0 email draft.
        deal_value: Expected deal value in USD.

    Returns:
        List of 4 created calendar event dictionaries.
    """
    return _create_followup_schedule(
        lead_name=lead_name,
        email_subject=email_subject,
        deal_value=deal_value,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
