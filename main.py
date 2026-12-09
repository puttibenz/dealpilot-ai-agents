"""
DealPilot Unified CLI Entry Point
Runs the 4-Agent Sequential Pipeline (CRM -> Research -> Writer -> Scheduler)
via Google ADK SequentialAgent + FastMCP stdio servers.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agents.orchestrator import create_orchestrator
from agents.writer_agent import load_sdr_style
from config import PROJECT_ROOT, get_settings
from mcp_servers.factory import close_toolsets
from utils.logging import mask_pii

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


STEP_LABELS = {
    "crm_agent": "[Step 1] Ranking CRM leads via CRM Agent (CRM MCP)...",
    "research_agent": "[Step 2] Researching prospect companies via Research Agent (Web Search MCP)...",
    "writer_agent": "[Step 3] Drafting persona-matched outreach emails via Writer Agent...",
    "scheduler_agent": "[Step 4] Scheduling calendar cadences & delivering briefing via Scheduler Agent (Calendar + Gmail MCP)...",
}


def _safe_print(msg: str) -> None:
    print(mask_pii(msg), flush=True)


def _extract_mcp_text(result: Any) -> Any:
    """Parse JSON or text payload returned by an MCP ClientSession.call_tool()."""
    if getattr(result, "structuredContent", None) is not None:
        sc = result.structuredContent
        if isinstance(sc, dict) and list(sc.keys()) == ["result"]:
            return sc["result"]
        return sc

    chunks = []
    for content in getattr(result, "content", []) or []:
        text = getattr(content, "text", None)
        if text:
            chunks.append(text)
    if not chunks:
        return None
    if len(chunks) == 1:
        try:
            return json.loads(chunks[0])
        except json.JSONDecodeError:
            return chunks[0]
    parsed_items = []
    for chunk in chunks:
        try:
            parsed_items.append(json.loads(chunk))
        except json.JSONDecodeError:
            parsed_items.append(chunk)
    return parsed_items


def _normalize_state_value(val: Any) -> Any:
    if isinstance(val, str):
        stripped = val.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                return val
    return val


async def run_live_adk_pipeline(
    sdr_id: str,
    csv_path: str,
    top_n: int,
    output_path: str,
    recipient_email: str,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute the full 4-agent ADK SequentialAgent pipeline with real FastMCP servers."""
    settings = get_settings()
    resolved_model = model or settings.adk_model
    api_key = settings.google_api_key or os.getenv("GOOGLE_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "GOOGLE_API_KEY is not configured. Set it in .env / Secret Manager or run with --demo-mode."
        )

    sdr_profile = load_sdr_style(sdr_id)
    pipeline, toolsets = create_orchestrator(model=resolved_model)
    session_service = InMemorySessionService()

    initial_state = {
        "csv_path": csv_path,
        "top_n": top_n,
        "sdr_id": sdr_id,
        "sdr_profile": sdr_profile,
        "recipient_email": recipient_email,
        "output_path": output_path,
    }
    session_id = f"dealpilot_{int(time.time())}"
    await session_service.create_session(
        app_name="dealpilot_orchestrator",
        user_id=sdr_id,
        session_id=session_id,
        state=initial_state,
    )

    runner = Runner(
        agent=pipeline,
        session_service=session_service,
        app_name="dealpilot_orchestrator",
    )

    user_message = types.Content(
        role="user",
        parts=[
            types.Part(
                text=(
                    f"Run the end-to-end DealPilot Daily Sales Briefing pipeline for SDR '{sdr_id}' "
                    f"using CRM file '{csv_path}' (top {top_n} leads), save HTML to '{output_path}', "
                    f"and deliver briefing to '{recipient_email}'."
                )
            )
        ],
    )

    agent_metrics: Dict[str, Dict[str, Any]] = {
        name: {
            "agent_name": name,
            "latency_ms": 0.0,
            "prompt_tokens": 0,
            "candidates_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "mcp_tool_calls": 0,
            "mcp_tool_names": [],
        }
        for name in ("crm_agent", "research_agent", "writer_agent", "scheduler_agent")
    }

    active_agent: Optional[str] = None
    active_started = time.perf_counter()
    pipeline_started = active_started

    _safe_print(f"Starting DealPilot SequentialAgent Pipeline (model={resolved_model}, sdr={sdr_id})")

    try:
        async for event in runner.run_async(
            user_id=sdr_id,
            session_id=session_id,
            new_message=user_message,
        ):
            author = getattr(event, "author", None)
            if author in agent_metrics and author != active_agent:
                now = time.perf_counter()
                if active_agent in agent_metrics:
                    agent_metrics[active_agent]["latency_ms"] += round(
                        (now - active_started) * 1000.0, 2
                    )
                active_agent = author
                active_started = now
                if author in STEP_LABELS:
                    _safe_print(STEP_LABELS[author])

            target_key = author if author in agent_metrics else active_agent
            if target_key:
                usage = getattr(event, "usage_metadata", None)
                if usage:
                    p_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
                    c_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
                    t_tok = int(getattr(usage, "total_token_count", 0) or (p_tok + c_tok))
                    agent_metrics[target_key]["prompt_tokens"] += p_tok
                    agent_metrics[target_key]["candidates_tokens"] += c_tok
                    agent_metrics[target_key]["total_tokens"] += t_tok

                if hasattr(event, "get_function_calls"):
                    fcalls = event.get_function_calls() or []
                    for fc in fcalls:
                        fc_name = getattr(fc, "name", "")
                        if fc_name and fc_name != "set_model_response":
                            agent_metrics[target_key]["mcp_tool_calls"] += 1
                            agent_metrics[target_key]["mcp_tool_names"].append(fc_name)

        now = time.perf_counter()
        if active_agent in agent_metrics:
            agent_metrics[active_agent]["latency_ms"] += round(
                (now - active_started) * 1000.0, 2
            )
    finally:
        await close_toolsets(toolsets)

    total_latency_ms = round((time.perf_counter() - pipeline_started) * 1000.0, 2)
    for m in agent_metrics.values():
        m["estimated_cost_usd"] = settings.estimate_cost_usd(
            resolved_model, m["prompt_tokens"], m["candidates_tokens"]
        )

    final_session = await session_service.get_session(
        app_name="dealpilot_orchestrator",
        user_id=sdr_id,
        session_id=session_id,
    )
    final_state = final_session.state if final_session else {}

    return {
        "mode": "live",
        "model": resolved_model,
        "sdr_id": sdr_id,
        "sdr_profile": sdr_profile,
        "ranked_leads": _normalize_state_value(final_state.get("ranked_leads")),
        "company_research": _normalize_state_value(final_state.get("company_research")),
        "email_drafts": _normalize_state_value(final_state.get("email_drafts")),
        "scheduler_result": _normalize_state_value(final_state.get("scheduler_result")),
        "output_path": output_path,
        "recipient_email": recipient_email,
        "telemetry": {
            "total_latency_ms": total_latency_ms,
            "agents": agent_metrics,
        },
        "timestamp": datetime.now().isoformat(),
    }


def _build_demo_draft(
    lead: Dict[str, Any], research: Dict[str, Any], sdr_profile: Dict[str, Any]
) -> Dict[str, Any]:
    """Generate a deterministic, persona-faithful draft grounded in MCP research output."""
    sdr_id = sdr_profile.get("sdr_id", "sdr_001")
    sdr_name = sdr_profile.get("sdr_name", "Somchai")
    first_name = str(lead.get("name", "there")).split()[0]
    company = str(lead.get("company", "your team"))
    news_list = research.get("recent_news") or [f"{company}'s latest platform growth"]
    pain_list = research.get("pain_points") or ["manual workflow bottlenecks"]
    lead_news = str(news_list[0])
    primary_pain = str(pain_list[0]).rstrip(".")

    if sdr_id == "sdr_002":
        subject = f"Quick note on {company}'s latest news"[:60]
        opening_hook = f"Saw the latest update about {company}—awesome momentum!"
        body = (
            f"Hi {first_name},\n\n"
            f"{opening_hook} Specifically: {lead_news[:90]}.\n\n"
            f"When scaling that fast, teams often run into {primary_pain.lower()}. "
            f"We built AI agents that cut manual ops bottlenecks by 35% without adding headcount.\n\n"
            f"Do you have 10 minutes for a quick chat this week? Let me know what day works!\n\n"
            f"Talk soon,\n{sdr_name}"
        )
        notes = (
            f"Casual persona (sdr_002): Hi greeting, news-led hook on {company}, "
            f"concise pain-point bridge, 10-min chat CTA."
        )
    else:
        subject = f"Operational Efficiency & ROI Proposal for {company}"[:60]
        opening_hook = (
            f"Following {company}'s recent momentum ({lead_news[:70]}), "
            f"I wanted to share relevant benchmark metrics."
        )
        body = (
            f"Dear {first_name},\n\n"
            f"{opening_hook}\n\n"
            f"Enterprise teams scaling at {company}'s pace commonly face {primary_pain.lower()}. "
            f"Our multi-agent automation platform has helped comparable organizations reduce manual "
            f"reporting overhead by 30% and accelerate response SLAs by 40% within Q1.\n\n"
            f"I would welcome a brief 15-minute call this Thursday at 10:00 AM to review the ROI "
            f"analysis. Would you be available?\n\n"
            f"Best regards,\n{sdr_name}\nBusiness Development Department"
        )
        notes = (
            f"Formal metrics-driven persona (sdr_001): Dear greeting, ROI statistics (30%/40%), "
            f"research-grounded hook on {company}, structured closing."
        )

    return {
        "lead_id": lead.get("id", ""),
        "lead_name": lead.get("name", ""),
        "company": company,
        "subject": subject,
        "body": body,
        "opening_hook": opening_hook,
        "personalization_notes": notes,
    }


async def run_mcp_demo_pipeline(
    sdr_id: str,
    csv_path: str,
    top_n: int,
    output_path: str,
    recipient_email: str,
) -> Dict[str, Any]:
    """
    Execute the full pipeline end-to-end across all 4 real FastMCP stdio servers
    without calling external LLM APIs (for offline demos, Playwright recordings, and CI eval).
    """
    settings = get_settings()
    sdr_profile = load_sdr_style(sdr_id)
    pipeline_started = time.perf_counter()

    server_env = dict(os.environ)
    server_env["PYTHONUNBUFFERED"] = "1"
    server_env["PYTHONPATH"] = str(PROJECT_ROOT)

    agent_metrics: Dict[str, Dict[str, Any]] = {
        name: {
            "agent_name": name,
            "latency_ms": 0.0,
            "prompt_tokens": 0,
            "candidates_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "mcp_tool_calls": 0,
            "mcp_tool_names": [],
        }
        for name in ("crm_agent", "research_agent", "writer_agent", "scheduler_agent")
    }

    _safe_print(
        f"Starting DealPilot MCP Demo Pipeline (mode=demo, sdr={sdr_id}, search={settings.search_mode})"
    )

    async def _open_mcp_session(
        stack: AsyncExitStack, module_name: str
    ) -> ClientSession:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", module_name],
            env=server_env,
            cwd=str(PROJECT_ROOT),
        )
        read_stream, write_stream = await stack.enter_async_context(
            stdio_client(params)
        )
        session = await stack.enter_async_context(
            ClientSession(read_stream, write_stream)
        )
        await session.initialize()
        return session

    async with AsyncExitStack() as stack:
        crm_session = await _open_mcp_session(stack, "mcp_servers.crm_server")
        ws_session = await _open_mcp_session(stack, "mcp_servers.web_search_server")
        cal_session = await _open_mcp_session(stack, "mcp_servers.calendar_server")
        gmail_session = await _open_mcp_session(stack, "mcp_servers.gmail_server")

        # Step 1: CRM MCP
        _safe_print(STEP_LABELS["crm_agent"])
        t0 = time.perf_counter()
        crm_res = await crm_session.call_tool(
            "fetch_and_rank_leads", {"filepath": csv_path, "top_n": top_n}
        )
        ranked_list = _extract_mcp_text(crm_res) or []
        ranked_leads_payload = {"ranked_leads": ranked_list}
        agent_metrics["crm_agent"]["latency_ms"] = round(
            (time.perf_counter() - t0) * 1000.0, 2
        )
        agent_metrics["crm_agent"]["mcp_tool_calls"] = 1
        agent_metrics["crm_agent"]["mcp_tool_names"] = ["fetch_and_rank_leads"]

        # Step 2: Research MCP
        _safe_print(STEP_LABELS["research_agent"])
        t0 = time.perf_counter()
        research_results: List[Dict[str, Any]] = []
        seen_companies = set()
        for item in ranked_list:
            company = str(item.get("lead", {}).get("company", "")).strip()
            if not company or company in seen_companies:
                continue
            seen_companies.add(company)
            ws_res = await ws_session.call_tool("research_company", {"company": company})
            res_dict = _extract_mcp_text(ws_res)
            if isinstance(res_dict, dict):
                research_results.append(res_dict)
                agent_metrics["research_agent"]["mcp_tool_calls"] += 1
                agent_metrics["research_agent"]["mcp_tool_names"].append(
                    "research_company"
                )
        company_research_payload = {"research_results": research_results}
        agent_metrics["research_agent"]["latency_ms"] = round(
            (time.perf_counter() - t0) * 1000.0, 2
        )

        # Step 3: Writer (Persona-faithful local synthesis in demo mode)
        _safe_print(STEP_LABELS["writer_agent"])
        t0 = time.perf_counter()
        research_by_company = {
            str(r.get("company", "")).lower().strip(): r for r in research_results
        }
        drafts: List[Dict[str, Any]] = []
        for item in ranked_list:
            lead = item.get("lead", {})
            c_key = str(lead.get("company", "")).lower().strip()
            drafts.append(
                _build_demo_draft(
                    lead, research_by_company.get(c_key, {}), sdr_profile
                )
            )
        email_drafts_payload = {"drafts": drafts}
        agent_metrics["writer_agent"]["latency_ms"] = round(
            (time.perf_counter() - t0) * 1000.0, 2
        )

        # Step 4: Scheduler (Calendar MCP + Gmail MCP)
        _safe_print(STEP_LABELS["scheduler_agent"])
        t0 = time.perf_counter()
        draft_by_id = {d["lead_id"]: d for d in drafts}
        briefing_items: List[Dict[str, Any]] = []
        all_events: List[Dict[str, Any]] = []

        for item in ranked_list:
            lead = item.get("lead", {})
            c_key = str(lead.get("company", "")).lower().strip()
            draft = draft_by_id.get(lead.get("id", ""), {})
            cal_res = await cal_session.call_tool(
                "create_followup_schedule",
                {
                    "lead_name": lead.get("name", ""),
                    "email_subject": draft.get("subject", "Follow-up"),
                    "deal_value": float(lead.get("deal_value", 0.0)),
                },
            )
            events = _extract_mcp_text(cal_res) or []
            if isinstance(events, dict):
                events = [events]
            all_events.extend(events)
            agent_metrics["scheduler_agent"]["mcp_tool_calls"] += 1
            agent_metrics["scheduler_agent"]["mcp_tool_names"].append(
                "create_followup_schedule"
            )

            briefing_items.append(
                {
                    "priority": item.get("priority"),
                    "score": item.get("score"),
                    "lead": lead,
                    "research": research_by_company.get(c_key, {}),
                    "email_draft": draft,
                    "calendar_schedule": events,
                }
            )

        gen_res = await gmail_session.call_tool(
            "generate_and_save_briefing",
            {
                "leads_data_json": json.dumps(briefing_items, ensure_ascii=False),
                "sdr_name": sdr_profile.get("sdr_name", "Somchai"),
                "style_description": sdr_profile.get("style_description", ""),
                "output_path": output_path,
            },
        )
        gen_info = _extract_mcp_text(gen_res) or {}
        saved_path = gen_info.get("html_path", output_path)
        agent_metrics["scheduler_agent"]["mcp_tool_calls"] += 1
        agent_metrics["scheduler_agent"]["mcp_tool_names"].append(
            "generate_and_save_briefing"
        )

        send_res = await gmail_session.call_tool(
            "send_briefing_from_file",
            {"html_path": saved_path, "recipient_email": recipient_email},
        )
        send_info = _extract_mcp_text(send_res) or {}
        agent_metrics["scheduler_agent"]["mcp_tool_calls"] += 1
        agent_metrics["scheduler_agent"]["mcp_tool_names"].append(
            "send_briefing_from_file"
        )

        scheduler_payload = {
            "scheduled_events": all_events,
            "briefing_sent": bool(send_info.get("sent", False)),
            "briefing_recipient": recipient_email,
            "briefing_html_path": str(saved_path),
        }
        agent_metrics["scheduler_agent"]["latency_ms"] = round(
            (time.perf_counter() - t0) * 1000.0, 2
        )

    total_latency_ms = round((time.perf_counter() - pipeline_started) * 1000.0, 2)
    return {
        "mode": "demo",
        "model": "deterministic-mcp-demo",
        "sdr_id": sdr_id,
        "sdr_profile": sdr_profile,
        "ranked_leads": ranked_leads_payload,
        "company_research": company_research_payload,
        "email_drafts": email_drafts_payload,
        "scheduler_result": scheduler_payload,
        "output_path": str(saved_path),
        "recipient_email": recipient_email,
        "telemetry": {
            "total_latency_ms": total_latency_ms,
            "agents": agent_metrics,
        },
        "timestamp": datetime.now().isoformat(),
    }


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    settings = get_settings()
    parser = argparse.ArgumentParser(
        description="DealPilot Multi-Agent Sales Briefing CLI (ADK SequentialAgent + FastMCP)"
    )
    parser.add_argument(
        "--sdr-id",
        type=str,
        default=settings.default_sdr_id,
        help="SDR persona ID (e.g., sdr_001 = Somchai, sdr_002 = Kevin)",
    )
    parser.add_argument(
        "--csv",
        type=str,
        default=settings.crm_csv_path,
        help="Path to CRM CSV data file",
    )
    parser.add_argument(
        "--top-n",
        type=int,
        default=settings.default_top_n,
        help="Number of top prioritized leads to process",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=settings.briefing_output_path,
        help="Destination path for generated HTML briefing report",
    )
    parser.add_argument(
        "--recipient-email",
        type=str,
        default=settings.briefing_recipient_email,
        help="Recipient email address for Daily Briefing delivery",
    )
    parser.add_argument(
        "--search-mode",
        choices=["auto", "live", "mock"],
        default=settings.search_mode,
        help="Web search mode override for Research MCP server",
    )
    parser.add_argument(
        "--integration-mode",
        choices=["auto", "live", "mock"],
        default=settings.integration_mode,
        help="Google Calendar/Gmail integration mode override",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=settings.adk_model,
        help="Override Gemini model name (defaults to config.ADK_MODEL)",
    )
    parser.add_argument(
        "--demo-mode",
        action="store_true",
        help="Run deterministic local synthesis over real FastMCP stdio servers (no LLM API key required)",
    )
    parser.add_argument(
        "--metrics-out",
        type=str,
        default="",
        help="Optional path to save JSON telemetry & execution summary",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    os.environ["SEARCH_MODE"] = args.search_mode
    os.environ["INTEGRATION_MODE"] = args.integration_mode

    csv_resolved = Path(args.csv)
    if not csv_resolved.is_absolute() and not csv_resolved.exists():
        csv_resolved = PROJECT_ROOT / args.csv
    if not csv_resolved.exists():
        _safe_print(f"ERROR: CRM CSV file not found at {csv_resolved}")
        return 1

    try:
        if args.demo_mode:
            result = asyncio.run(
                run_mcp_demo_pipeline(
                    sdr_id=args.sdr_id,
                    csv_path=str(args.csv),
                    top_n=args.top_n,
                    output_path=args.output,
                    recipient_email=args.recipient_email,
                )
            )
        else:
            result = asyncio.run(
                run_live_adk_pipeline(
                    sdr_id=args.sdr_id,
                    csv_path=str(args.csv),
                    top_n=args.top_n,
                    output_path=args.output,
                    recipient_email=args.recipient_email,
                    model=args.model,
                )
            )
    except Exception as exc:
        _safe_print(f"ERROR: Pipeline failed: {exc}")
        return 1

    if args.metrics_out:
        metrics_path = Path(args.metrics_out)
        metrics_path.parent.mkdir(parents=True, exist_ok=True)
        metrics_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    sched = result.get("scheduler_result") or {}
    telemetry = result.get("telemetry") or {}
    _safe_print("=" * 72)
    _safe_print(
        f"DealPilot Pipeline Complete | mode={result.get('mode')} | "
        f"total_latency={telemetry.get('total_latency_ms')}ms | "
        f"html={sched.get('briefing_html_path', args.output)}"
    )
    _safe_print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
