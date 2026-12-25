"""
Standalone Deterministic MCP Demo Pipeline CLI.
Executes all 4 pruned FastMCP stdio servers end-to-end without calling external LLM APIs
(for offline demos, Playwright recordings, and local evaluation).
Uses least-privilege MCP server environments and grounded SDR value propositions.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from agents.writer_agent import load_sdr_style  # noqa: E402
from config import PROJECT_ROOT, get_settings  # noqa: E402
from mcp_servers.factory import build_server_env, resolve_data_path  # noqa: E402
from security.paths import validate_identifier  # noqa: E402
from security.policies import assert_briefing_recipient_allowed  # noqa: E402
from utils.logging import mask_pii  # noqa: E402

STEP_LABELS: dict[str, str] = {
    "crm_agent": "[Step 1] Ranking CRM leads via CRM MCP...",
    "research_agent": "[Step 2] Researching prospect companies via Web Search MCP...",
    "writer_agent": "[Step 3] Synthesizing persona-matched demo drafts...",
    "scheduler_agent": "[Step 4] Scheduling calendar cadences & delivering briefing via Calendar + Gmail MCP...",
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


def _build_demo_draft(
    lead: dict[str, Any],
    research: dict[str, Any],
    sdr_profile: dict[str, Any],
) -> dict[str, Any]:
    """
    Generate a deterministic, persona-faithful demo outreach draft grounded strictly
    in MCP research output and the SDR profile's approved_value_props.
    """
    sdr_id = str(sdr_profile.get("sdr_id", "sdr_001"))
    sdr_name = str(sdr_profile.get("sdr_name", "Somchai"))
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
            f"When scaling that fast, lean revenue teams often hit {primary_pain.lower()}. "
            f"We built AI-assisted daily briefings that cut manual research overhead by up to 30% "
            f"without adding headcount, with human review before anything goes out.\n\n"
            f"Got 10 minutes for a quick chat this week? Let me know what day works best!\n\n"
            f"Talk soon,\n{sdr_name}"
        )
        notes = (
            f"Casual persona (sdr_002): Hi greeting, news-led hook on {company}, "
            f"approved 30% benchmark value prop, 10-min chat CTA."
        )
    else:
        subject = f"Operational Efficiency Overview for {company}"[:60]
        opening_hook = (
            f"Following {company}'s recent momentum ({lead_news[:65]}), "
            f"I wanted to share relevant benchmark insights."
        )
        body = (
            f"Dear {first_name},\n\n"
            f"{opening_hook}\n\n"
            f"Enterprise teams scaling at {company}'s pace commonly face {primary_pain.lower()}. "
            f"In internal benchmarks, our automated multi-agent prioritization platform reduces "
            f"manual daily SDR briefing preparation overhead by up to 30% while maintaining "
            f"audit-ready governance and human-in-the-loop approval gates.\n\n"
            f"I would appreciate a brief 15-minute call this Thursday at 10:00 AM to review "
            f"how this applies to your team. Would you be available?\n\n"
            f"Best regards,\n{sdr_name}\nBusiness Development Department"
        )
        notes = (
            f"Formal metrics-driven persona (sdr_001): Dear greeting, approved 30% benchmark, "
            f"research-grounded hook on {company}, structured closing."
        )

    return {
        "lead_id": str(lead.get("id", "")),
        "lead_name": str(lead.get("name", "")),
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
    *,
    search_mode: str | None = None,
    integration_mode: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Execute the demo pipeline end-to-end across all 4 pruned FastMCP stdio servers
    without external LLM API calls or global `os.environ` mutations.
    """
    settings = get_settings()
    if settings.app_env == "prod":
        raise RuntimeError("Demo MCP pipeline is disabled in APP_ENV=prod.")
    if isinstance(top_n, bool) or int(top_n) < 1:
        raise ValueError(f"top_n must be >= 1 (got {top_n!r}).")

    resolved_sdr_id = validate_identifier(sdr_id, field_name="sdr_id")
    sdr_profile = load_sdr_style(resolved_sdr_id)
    validated_recipient = assert_briefing_recipient_allowed(
        recipient_email,
        settings.allowed_briefing_domains,
        app_env=settings.app_env,
    )
    resolved_output = str(
        resolve_data_path(
            output_path,
            allowed_dir=PROJECT_ROOT / "data",
            allowed_suffixes=(".html",),
        )
    )
    resolved_csv = str(
        resolve_data_path(
            csv_path,
            allowed_dir=PROJECT_ROOT / "data",
            allowed_suffixes=(".csv",),
        )
    )

    resolved_search = (search_mode or settings.search_mode).strip().lower()
    resolved_integration = (integration_mode or settings.integration_mode).strip().lower()
    run_id = uuid.uuid4().hex
    pipeline_started = time.perf_counter()

    agent_metrics: dict[str, dict[str, Any]] = {
        name: {
            "agent_name": name,
            "latency_ms": 0.0,
            "prompt_tokens": 0,
            "candidates_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "llm_calls": 0,
            "mcp_tool_calls": 0,
            "mcp_tool_names": [],
        }
        for name in ("crm_agent", "research_agent", "writer_agent", "scheduler_agent")
    }

    _safe_print(
        f"Starting DealPilot MCP Demo Pipeline (run_id={run_id}, sdr={resolved_sdr_id}, "
        f"search={resolved_search}, integration={resolved_integration})"
    )

    async def _open_mcp_session(
        stack: AsyncExitStack,
        module_name: str,
        env_overrides: dict[str, str] | None = None,
    ) -> ClientSession:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", module_name],
            env=build_server_env(module_name, env_overrides=env_overrides),
            cwd=str(PROJECT_ROOT),
        )
        read_stream, write_stream = await stack.enter_async_context(stdio_client(params))
        session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
        await session.initialize()
        return session

    async with AsyncExitStack() as stack:
        crm_session = await _open_mcp_session(stack, "mcp_servers.crm_server")
        ws_session = await _open_mcp_session(
            stack,
            "mcp_servers.web_search_server",
            env_overrides={"SEARCH_MODE": resolved_search},
        )
        cal_session = await _open_mcp_session(
            stack,
            "mcp_servers.calendar_server",
            env_overrides={"INTEGRATION_MODE": resolved_integration},
        )
        gmail_session = await _open_mcp_session(
            stack,
            "mcp_servers.gmail_server",
            env_overrides={"INTEGRATION_MODE": resolved_integration},
        )

        # Step 1: CRM MCP
        _safe_print(STEP_LABELS["crm_agent"])
        t0 = time.perf_counter()
        crm_res = await crm_session.call_tool(
            "fetch_and_rank_leads",
            {"filepath": resolved_csv, "top_n": int(top_n)},
        )
        ranked_list = _extract_mcp_text(crm_res) or []
        ranked_leads_payload = {"ranked_leads": ranked_list}
        agent_metrics["crm_agent"]["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        agent_metrics["crm_agent"]["mcp_tool_calls"] = 1
        agent_metrics["crm_agent"]["mcp_tool_names"] = ["fetch_and_rank_leads"]

        # Step 2: Research MCP
        _safe_print(STEP_LABELS["research_agent"])
        t0 = time.perf_counter()
        research_results: list[dict[str, Any]] = []
        seen_companies: set[str] = set()
        for item in ranked_list:
            company = str(item.get("lead", {}).get("company", "")).strip()
            norm_key = company.lower().strip()
            if not norm_key or norm_key in seen_companies:
                continue
            seen_companies.add(norm_key)
            ws_res = await ws_session.call_tool("research_company", {"company": company})
            res_dict = _extract_mcp_text(ws_res)
            if isinstance(res_dict, dict):
                research_results.append(res_dict)
                agent_metrics["research_agent"]["mcp_tool_calls"] += 1
                agent_metrics["research_agent"]["mcp_tool_names"].append("research_company")
        company_research_payload = {"research_results": research_results}
        agent_metrics["research_agent"]["latency_ms"] = round(
            (time.perf_counter() - t0) * 1000.0, 2
        )

        # Step 3: Writer (Persona-faithful local demo synthesis)
        _safe_print(STEP_LABELS["writer_agent"])
        t0 = time.perf_counter()
        research_by_company = {
            str(r.get("company", "")).lower().strip(): r for r in research_results
        }
        drafts: list[dict[str, Any]] = []
        for item in ranked_list:
            lead = item.get("lead", {})
            c_key = str(lead.get("company", "")).lower().strip()
            drafts.append(_build_demo_draft(lead, research_by_company.get(c_key, {}), sdr_profile))
        email_drafts_payload = {"drafts": drafts}
        agent_metrics["writer_agent"]["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

        # Step 4: Scheduler (Calendar MCP + Gmail MCP)
        _safe_print(STEP_LABELS["scheduler_agent"])
        t0 = time.perf_counter()
        draft_by_id = {d["lead_id"]: d for d in drafts}
        briefing_items: list[dict[str, Any]] = []
        all_events: list[dict[str, Any]] = []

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
                    "sdr_timezone": str(sdr_profile.get("timezone") or "Asia/Bangkok"),
                    "idempotency_prefix": f"demo:{run_id}:{lead.get('id', '')}",
                    "dry_run": dry_run,
                },
            )
            events = _extract_mcp_text(cal_res) or []
            if isinstance(events, dict):
                events = [events]
            all_events.extend(events)
            agent_metrics["scheduler_agent"]["mcp_tool_calls"] += 1
            agent_metrics["scheduler_agent"]["mcp_tool_names"].append("create_followup_schedule")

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
                "output_path": resolved_output,
            },
        )
        gen_info = _extract_mcp_text(gen_res) or {}
        saved_path = str(gen_info.get("html_path", resolved_output))
        agent_metrics["scheduler_agent"]["mcp_tool_calls"] += 1
        agent_metrics["scheduler_agent"]["mcp_tool_names"].append("generate_and_save_briefing")

        send_res = await gmail_session.call_tool(
            "send_briefing_from_file",
            {
                "html_path": saved_path,
                "recipient_email": validated_recipient,
                "dry_run": dry_run,
            },
        )
        send_info = _extract_mcp_text(send_res) or {}
        agent_metrics["scheduler_agent"]["mcp_tool_calls"] += 1
        agent_metrics["scheduler_agent"]["mcp_tool_names"].append("send_briefing_from_file")

        scheduler_payload = {
            "scheduled_events": all_events,
            "briefing_sent": bool(send_info.get("sent", False)),
            "briefing_mode": str(send_info.get("mode", "dry_run" if dry_run else "mock")),
            "briefing_recipient": validated_recipient,
            "briefing_html_path": saved_path,
            "pending_approval_ids": [],
        }
        agent_metrics["scheduler_agent"]["latency_ms"] = round(
            (time.perf_counter() - t0) * 1000.0, 2
        )

    total_latency_ms = round((time.perf_counter() - pipeline_started) * 1000.0, 2)
    return {
        "run_id": run_id,
        "mode": "demo",
        "model": "deterministic-mcp-demo",
        "sdr_id": resolved_sdr_id,
        "sdr_profile": sdr_profile,
        "ranked_leads": ranked_leads_payload,
        "company_research": company_research_payload,
        "email_drafts": email_drafts_payload,
        "scheduler_result": scheduler_payload,
        "output_path": saved_path,
        "recipient_email": validated_recipient,
        "telemetry": {
            "total_latency_ms": total_latency_ms,
            "agents": agent_metrics,
        },
        "timestamp": datetime.now(UTC).isoformat(),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    settings = get_settings()
    parser = argparse.ArgumentParser(
        description="DealPilot Standalone Offline MCP Demo CLI (No LLM API Key Required)"
    )
    parser.add_argument(
        "--sdr-id",
        type=str,
        default=settings.default_sdr_id,
        help="SDR persona ID (e.g., sdr_001, sdr_002)",
    )
    parser.add_argument(
        "--csv",
        type=str,
        default=settings.crm_csv_path,
        help="Path to CRM CSV file inside data/",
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
        help="Destination HTML briefing path inside data/",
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
        default="mock",
        help="Search mode passed to Web Search MCP (default: mock)",
    )
    parser.add_argument(
        "--integration-mode",
        choices=["auto", "live", "mock"],
        default="mock",
        help="Integration mode passed to Calendar/Gmail MCP (default: mock)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run in dry-run mode without writing mock calendar/email logs",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.top_n < 1:
        _safe_print(f"ERROR: --top-n must be >= 1 (got {args.top_n}).")
        return 2

    try:
        result = asyncio.run(
            run_mcp_demo_pipeline(
                sdr_id=args.sdr_id,
                csv_path=args.csv,
                top_n=args.top_n,
                output_path=args.output,
                recipient_email=args.recipient_email,
                search_mode=args.search_mode,
                integration_mode=args.integration_mode,
                dry_run=args.dry_run,
            )
        )
    except Exception as exc:
        _safe_print(f"ERROR: Demo pipeline failed: {exc}")
        return 1

    sched = result.get("scheduler_result") or {}
    telemetry = result.get("telemetry") or {}
    _safe_print("=" * 72)
    _safe_print(
        f"DealPilot Demo Pipeline Complete | run_id={result.get('run_id')} | "
        f"total_latency={telemetry.get('total_latency_ms')}ms | "
        f"html={sched.get('briefing_html_path', args.output)}"
    )
    _safe_print("=" * 72)
    return 0


__all__ = [
    "_build_demo_draft",
    "main",
    "parse_args",
    "run_mcp_demo_pipeline",
]


if __name__ == "__main__":
    raise SystemExit(main())
