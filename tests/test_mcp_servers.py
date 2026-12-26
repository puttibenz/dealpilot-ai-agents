"""
Real End-to-End FastMCP Stdio Protocol, Pruned Tool Registry, Path Traversal Rejection,
Least-Privilege Environment Allowlist, and Google ADK McpToolset Tests.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import config
from config import PROJECT_ROOT
from mcp_servers.calendar_server import (
    create_followup_schedule as mcp_create_followup_schedule,
)
from mcp_servers.crm_server import fetch_and_rank_leads as mcp_fetch_and_rank_leads
from mcp_servers.factory import (
    SERVER_ENV_ALLOWLIST,
    build_server_env,
    build_stdio_toolset,
    build_streamable_http_toolset,
    close_toolsets,
    resolve_data_path,
)
from mcp_servers.gmail_server import _send_briefing_from_file_sync
from mcp_servers.gmail_server import generate_and_save_briefing as mcp_generate_and_save_briefing
from mcp_servers.gmail_server import send_briefing_from_file as mcp_send_briefing_from_file
from mcp_servers.web_search_server import research_company as mcp_research_company


def _server_env(module_name: str) -> dict[str, str]:
    overrides: dict[str, str] = {}
    if module_name == "mcp_servers.web_search_server":
        overrides["SEARCH_MODE"] = "mock"
    if module_name in {"mcp_servers.calendar_server", "mcp_servers.gmail_server"}:
        overrides["INTEGRATION_MODE"] = "mock"
    if module_name == "mcp_servers.gmail_server":
        overrides["ALLOWED_BRIEFING_DOMAINS"] = "example.com"
    return build_server_env(module_name, env_overrides=overrides)


def _decode_result(res: Any) -> Any:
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
async def test_all_pruned_fastmcp_servers_over_stdio_and_path_traversal_rejection() -> None:
    """
    Spawn all 4 FastMCP stdio servers and verify:
    - Exact pruned tool sets (dead tools & gmail send_email are NOT registered)
    - All surviving tools succeed cleanly over real stdio
    - Path traversal attempts are rejected by crm_server and gmail_server
    - Zero leftover files remain in data/
    """
    unique_html_rel = f"data/_test_mcp_briefing_{uuid.uuid4().hex[:10]}.html"
    unique_html_abs = PROJECT_ROOT / unique_html_rel

    try:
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
                    env=_server_env(module),
                    cwd=str(PROJECT_ROOT),
                )
                read_s, write_s = await stack.enter_async_context(stdio_client(params))
                session = await stack.enter_async_context(ClientSession(read_s, write_s))
                await session.initialize()
                sessions[key] = session

            # 1. CRM MCP Server — pruned to ONLY fetch_and_rank_leads
            crm_tools = {t.name for t in (await sessions["crm"].list_tools()).tools}
            assert crm_tools == {"fetch_and_rank_leads"}
            assert "fetch_leads" not in crm_tools
            assert "rank_crm_leads" not in crm_tools

            ranked_res = await sessions["crm"].call_tool(
                "fetch_and_rank_leads", {"filepath": "data/mock_crm.csv", "top_n": 3}
            )
            assert not ranked_res.isError
            ranked = _decode_result(ranked_res)
            assert isinstance(ranked, list)
            assert len(ranked) == 3

            # CRM path traversal rejected
            for bad_csv in ("../config.py", "/etc/passwd", "../pyproject.toml"):
                bad_crm_res = await sessions["crm"].call_tool(
                    "fetch_and_rank_leads", {"filepath": bad_csv, "top_n": 2}
                )
                assert bad_crm_res.isError is True

            # 2. Web Search MCP Server — pruned to ONLY research_company
            ws_tools = {t.name for t in (await sessions["web_search"].list_tools()).tools}
            assert ws_tools == {"research_company"}
            assert "search_company_news" not in ws_tools
            assert "extract_company_pain_points" not in ws_tools

            research_res = await sessions["web_search"].call_tool(
                "research_company", {"company": "Stripe"}
            )
            assert not research_res.isError
            research = _decode_result(research_res)
            assert isinstance(research, dict)
            assert research["company"] == "Stripe"
            assert len(research["recent_news"]) == 3

            # 3. Calendar MCP Server — pruned to ONLY create_followup_schedule
            cal_tools = {t.name for t in (await sessions["calendar"].list_tools()).tools}
            assert cal_tools == {"create_followup_schedule"}
            assert "create_followup_event" not in cal_tools

            cal_res = await sessions["calendar"].call_tool(
                "create_followup_schedule",
                {
                    "lead_name": "Alice Johnson",
                    "email_subject": "Enterprise Billing ROI",
                    "deal_value": 185000.0,
                    "dry_run": True,
                },
            )
            assert not cal_res.isError
            events = _decode_result(cal_res)
            assert isinstance(events, list)
            assert len(events) == 4
            assert all(ev["mode"] == "dry_run" for ev in events)

            # 4. Gmail MCP Server — pruned to ONLY generate_and_save_briefing & send_briefing_from_file
            gmail_tools = {t.name for t in (await sessions["gmail"].list_tools()).tools}
            assert gmail_tools == {
                "generate_and_save_briefing",
                "send_briefing_from_file",
            }
            assert "send_email" not in gmail_tools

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
                    "output_path": unique_html_rel,
                },
            )
            assert not gen_res.isError
            gen_info = _decode_result(gen_res)
            assert gen_info["success"] is True
            assert unique_html_abs.exists()
            html_text = unique_html_abs.read_text(encoding="utf-8")
            assert "DealPilot Daily Sales Briefing Report" in html_text

            # Gmail path traversal rejected on BOTH generate_and_save_briefing & send_briefing_from_file
            for bad_path in ("../secret.html", "/etc/passwd", "../config.py"):
                bad_gen = await sessions["gmail"].call_tool(
                    "generate_and_save_briefing",
                    {
                        "leads_data_json": json.dumps(briefing_items),
                        "sdr_name": "Somchai",
                        "style_description": "Formal",
                        "output_path": bad_path,
                    },
                )
                assert bad_gen.isError is True

                bad_send = await sessions["gmail"].call_tool(
                    "send_briefing_from_file",
                    {
                        "html_path": bad_path,
                        "recipient_email": "sdr@example.com",
                        "dry_run": True,
                    },
                )
                assert bad_send.isError is True

            # Valid send_briefing_from_file over stdio (dry_run=True to avoid polluting data/)
            send_res = await sessions["gmail"].call_tool(
                "send_briefing_from_file",
                {
                    "html_path": unique_html_rel,
                    "recipient_email": "sdr@example.com",
                    "dry_run": True,
                },
            )
            assert not send_res.isError
            send_info = _decode_result(send_res)
            assert send_info["sent"] is False
            assert send_info["mode"] == "dry_run"

            # In-process mock delivery check (isolated via conftest PROJECT_ROOT patch)
            os.environ["INTEGRATION_MODE"] = "mock"
            config.clear_settings_cache()
            inproc_send = _send_briefing_from_file_sync(
                unique_html_rel, "sdr@example.com", dry_run=False
            )
            assert inproc_send["sent"] is True
            assert inproc_send["mode"] == "mock"
    finally:
        if unique_html_abs.exists():
            unique_html_abs.unlink()


def test_factory_least_privilege_env_allowlist_and_streamable_http(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify SERVER_ENV_ALLOWLIST strips unrelated secrets and scopes TAVILY_API_KEY strictly."""
    fake_google = "AIza" + "ShouldNotLeakToMCP1234567890123"
    fake_hubspot = "pat" + "-na1-secret-hubspot"
    fake_tavily = "tvly" + "-allowed-for-web-search-only"
    monkeypatch.setenv("GOOGLE_API_KEY", fake_google)
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret:pw@host/db")
    monkeypatch.setenv("SESSION_SECRET_KEY", "super-secret-session-key")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "super-secret-fernet-key")
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", fake_hubspot)
    monkeypatch.setenv("TAVILY_API_KEY", fake_tavily)
    config.clear_settings_cache()

    forbidden_everywhere = (
        "GOOGLE_API_KEY",
        "DATABASE_URL",
        "SESSION_SECRET_KEY",
        "TOKEN_ENCRYPTION_KEY",
        "HUBSPOT_ACCESS_TOKEN",
    )

    for module_name in SERVER_ENV_ALLOWLIST:
        env = build_server_env(
            module_name,
            env_overrides={
                "GOOGLE_API_KEY": "injected-secret",
                "SEARCH_MODE": "mock",
                "INTEGRATION_MODE": "mock",
            },
        )
        for secret_key in forbidden_everywhere:
            assert secret_key not in env, f"{secret_key} leaked into {module_name}"

        if module_name == "mcp_servers.web_search_server":
            assert env.get("TAVILY_API_KEY") == fake_tavily
            assert env.get("SEARCH_MODE") == "mock"
            assert "INTEGRATION_MODE" not in env
        else:
            assert "TAVILY_API_KEY" not in env

    # Streamable HTTP toolset builder
    http_ts = build_streamable_http_toolset(
        "https://mcp.example.com/mcp",
        bearer_token="tok_123",
        tool_filter=["research_company"],
    )
    assert http_ts is not None
    with pytest.raises(ValueError, match="url must not be empty"):
        build_streamable_http_toolset("   ")

    # resolve_data_path containment
    safe = resolve_data_path("sub/report.html", allowed_dir=tmp_path, allowed_suffixes=(".html",))
    assert safe.is_relative_to(tmp_path.resolve())
    with pytest.raises(ValueError):
        resolve_data_path("../escape.html", allowed_dir=tmp_path, allowed_suffixes=(".html",))


@pytest.mark.asyncio
async def test_close_toolsets_logs_errors_and_adk_toolset_connects_cleanly() -> None:
    """Verify close_toolsets logs teardown errors cleanly and ADK McpToolset discovers pruned tool."""
    bad_ts = MagicMock()
    bad_ts.close = AsyncMock(side_effect=RuntimeError("pipe closed"))
    good_ts = MagicMock()
    good_ts.close = AsyncMock(return_value=None)

    with patch("mcp_servers.factory.log_warning") as mock_warn:
        await close_toolsets([bad_ts, None, good_ts])  # type: ignore[list-item]
    assert mock_warn.called
    good_ts.close.assert_awaited_once()

    toolset = build_stdio_toolset("mcp_servers.crm_server")
    try:
        tools = await toolset.get_tools()
        names = {t.name for t in tools}
        assert names == {"fetch_and_rank_leads"}
    finally:
        await close_toolsets([toolset])


@pytest.mark.asyncio
async def test_mcp_server_tool_handlers_in_process_and_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise all 4 pruned MCP server tool functions in-process for edge cases and coverage."""
    monkeypatch.setenv("SEARCH_MODE", "mock")
    monkeypatch.setenv("INTEGRATION_MODE", "mock")
    config.clear_settings_cache()

    # 1. CRM server
    ranked = await mcp_fetch_and_rank_leads("data/mock_crm.csv", top_n=2)
    assert len(ranked) == 2
    with pytest.raises(ValueError, match="top_n must be >= 1"):
        await mcp_fetch_and_rank_leads("data/mock_crm.csv", top_n=0)

    # 2. Web search server
    research = await mcp_research_company("Stripe")
    assert research["company"] == "Stripe"
    with pytest.raises(ValueError, match="company must not be empty"):
        await mcp_research_company("   ")

    # 3. Calendar server
    events = await mcp_create_followup_schedule(
        lead_name="Alice Johnson",
        email_subject="Billing ROI",
        deal_value=185000.0,
        idempotency_prefix="mcp_inproc_1",
        dry_run=True,
    )
    assert len(events) == 4
    assert all(ev["mode"] == "dry_run" for ev in events)

    # 4. Gmail server (markdown code-fenced dict wrapper + send + missing file error)
    rel_html = f"data/_test_inproc_briefing_{uuid.uuid4().hex[:10]}.html"
    abs_html = PROJECT_ROOT / rel_html
    try:
        fenced_json = (
            "```json\n"
            + json.dumps(
                {
                    "items": [
                        {
                            "priority": 1,
                            "score": ranked[0]["score"],
                            "lead": ranked[0]["lead"],
                            "research": research,
                            "email_draft": {
                                "subject": "Billing ROI",
                                "body": "Dear Alice,\n\nTest.\n\nBest regards,\nSomchai",
                                "opening_hook": "Following Stripe...",
                                "personalization_notes": "Stripe hook",
                            },
                            "calendar_schedule": events,
                        }
                    ]
                }
            )
            + "\n```"
        )
        gen = await mcp_generate_and_save_briefing(
            leads_data_json=fenced_json,
            sdr_name="Somchai",
            style_description="Formal",
            output_path=rel_html,
        )
        assert gen["success"] is True
        assert gen["lead_count"] == 1

        sent = await mcp_send_briefing_from_file(
            html_path=rel_html,
            recipient_email="sdr@example.com",
            dry_run=False,
        )
        assert sent["sent"] is True
        assert sent["mode"] == "mock"

        with pytest.raises(FileNotFoundError):
            await mcp_send_briefing_from_file(
                html_path="data/_nonexistent_briefing_xyz.html",
                recipient_email="sdr@example.com",
            )
    finally:
        if abs_html.exists():
            abs_html.unlink()
