"""
Real End-to-End MCP Protocol & Google ADK McpToolset Tests
Spawns all 4 FastMCP stdio servers as real child processes and verifies tool discovery & calls.
"""

from __future__ import annotations

import json
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from config import PROJECT_ROOT
from mcp_servers.factory import build_stdio_toolset, close_toolsets


def _server_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["SEARCH_MODE"] = "mock"
    env["INTEGRATION_MODE"] = "mock"
    return env


def _decode_result(res) -> object:
    if getattr(res, "structuredContent", None) is not None:
        sc = res.structuredContent
        if isinstance(sc, dict) and list(sc.keys()) == ["result"]:
            return sc["result"]
        return sc
    texts = [c.text for c in res.content if getattr(c, "text", None)]
    if len(texts) == 1:
        return json.loads(texts[0])
    return [json.loads(t) for t in texts]


@pytest.mark.asyncio
async def test_all_fastmcp_servers_over_stdio(tmp_path: Path):
    """Verify crm, web_search, calendar, and gmail FastMCP servers over real MCP stdio."""
    env = _server_env()

    async with AsyncExitStack() as stack:
        sessions: dict[str, ClientSession] = {}
        for key, module in [
            ("crm", "mcp_servers.crm_server"),
            ("web_search", "mcp_servers.web_search_server"),
            ("calendar", "mcp_servers.calendar_server"),
            ("gmail", "mcp_servers.gmail_server"),
        ]:
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", module],
                env=env,
                cwd=str(PROJECT_ROOT),
            )
            read_s, write_s = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(read_s, write_s))
            await session.initialize()
            sessions[key] = session

        # 1. CRM MCP Server
        crm_tools = {t.name for t in (await sessions["crm"].list_tools()).tools}
        assert {"fetch_leads", "rank_crm_leads", "fetch_and_rank_leads"}.issubset(
            crm_tools
        )
        ranked_res = await sessions["crm"].call_tool(
            "fetch_and_rank_leads", {"filepath": "data/mock_crm.csv", "top_n": 3}
        )
        ranked = _decode_result(ranked_res)
        assert isinstance(ranked, list) and len(ranked) == 3

        # 2. Web Search MCP Server
        ws_tools = {t.name for t in (await sessions["web_search"].list_tools()).tools}
        assert {
            "search_company_news",
            "extract_company_pain_points",
            "research_company",
        }.issubset(ws_tools)
        research_res = await sessions["web_search"].call_tool(
            "research_company", {"company": "Stripe"}
        )
        research = _decode_result(research_res)
        assert isinstance(research, dict)
        assert research["company"] == "Stripe"
        assert len(research["recent_news"]) == 3

        # 3. Calendar MCP Server
        cal_tools = {t.name for t in (await sessions["calendar"].list_tools()).tools}
        assert {"create_followup_event", "create_followup_schedule"}.issubset(
            cal_tools
        )
        cal_res = await sessions["calendar"].call_tool(
            "create_followup_schedule",
            {
                "lead_name": "Alice Johnson",
                "email_subject": "Enterprise Billing ROI",
                "deal_value": 185000.0,
            },
        )
        events = _decode_result(cal_res)
        assert isinstance(events, list) and len(events) == 4

        # 4. Gmail MCP Server
        gmail_tools = {t.name for t in (await sessions["gmail"].list_tools()).tools}
        assert {
            "generate_and_save_briefing",
            "send_briefing_from_file",
            "send_email",
        }.issubset(gmail_tools)
        briefing_out = tmp_path / "test_briefing.html"
        briefing_items = [
            {
                "priority": 1,
                "score": ranked[0]["score"],
                "lead": ranked[0]["lead"],
                "research": research,
                "email_draft": {
                    "subject": "Enterprise Billing ROI",
                    "body": "Dear Alice,\n\nTest body.\n\nBest regards,\nSomchai",
                    "opening_hook": "Following Stripe's expansion...",
                    "personalization_notes": "Stripe billing hook",
                },
                "calendar_schedule": events,
            }
        ]
        gen_res = await sessions["gmail"].call_tool(
            "generate_and_save_briefing",
            {
                "leads_data_json": json.dumps(briefing_items),
                "sdr_name": "Somchai",
                "style_description": "Formal & metrics-driven",
                "output_path": str(briefing_out),
            },
        )
        gen_info = _decode_result(gen_res)
        assert gen_info["success"] is True
        assert briefing_out.exists()
        assert "DealPilot Daily Sales Briefing Report" in briefing_out.read_text(
            encoding="utf-8"
        )

        send_res = await sessions["gmail"].call_tool(
            "send_briefing_from_file",
            {
                "html_path": str(briefing_out),
                "recipient_email": "sdr@example.com",
            },
        )
        send_info = _decode_result(send_res)
        assert send_info["sent"] is True
        assert send_info["mode"] == "mock"


@pytest.mark.asyncio
async def test_adk_mcp_toolset_connects_cleanly():
    """Verify Google ADK McpToolset discovers tools from FastMCP stdio server."""
    toolset = build_stdio_toolset("mcp_servers.crm_server")
    try:
        tools = await toolset.get_tools()
        names = {t.name for t in tools}
        assert "fetch_and_rank_leads" in names
    finally:
        await close_toolsets([toolset])
