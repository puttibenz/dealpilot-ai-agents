"""
Scheduler Agent — Agent 4
Schedules follow-up calendar events and delivers the HTML Daily Briefing via Calendar & Gmail FastMCP servers.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List, Optional

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.mcp_tool import McpToolset
from pydantic import BaseModel, Field

from agents.writer_agent import load_sdr_style
from config import build_adk_gemini_model, get_settings
from mcp_servers.factory import build_stdio_toolset


class CalendarEventSchema(BaseModel):
    event_id: str = Field(description="Created calendar event ID")
    link: str = Field(description="Google Calendar event link")
    title: str = Field(description="Calendar event title")
    date: str = Field(description="Scheduled date (YYYY-MM-DD)")
    mode: str = Field(description="Operation mode: real or mock")


class SchedulerAgentOutputSchema(BaseModel):
    scheduled_events: List[CalendarEventSchema] = Field(
        description="List of all scheduled calendar events across all leads"
    )
    briefing_sent: bool = Field(
        description="Status indicating if the Daily Briefing email was sent/logged successfully"
    )
    briefing_recipient: str = Field(
        description="Recipient email address of the Daily Briefing report"
    )
    briefing_html_path: str = Field(
        description="File path to the generated HTML briefing report"
    )


PROMPT_PATH = (
    Path(__file__).resolve().parent.parent / "prompts" / "scheduler_agent_prompt.txt"
)
SCHEDULER_AGENT_INSTRUCTION = PROMPT_PATH.read_text(encoding="utf-8")


def _safe_state_dict(state: Any, key: str) -> Any:
    val = state.get(key) if hasattr(state, "get") else None
    if isinstance(val, str):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val
    return val


def _build_scheduler_instruction(readonly_context: ReadonlyContext) -> str:
    settings = get_settings()
    state = readonly_context.state

    ranked_leads = _safe_state_dict(state, "ranked_leads") or {}
    company_research = _safe_state_dict(state, "company_research") or {}
    email_drafts = _safe_state_dict(state, "email_drafts") or {}
    sdr_profile = _safe_state_dict(state, "sdr_profile")

    if not isinstance(sdr_profile, dict):
        sdr_id = (
            state.get("sdr_id") if hasattr(state, "get") else None
        ) or settings.default_sdr_id
        sdr_profile = load_sdr_style(str(sdr_id))

    recipient_email = (
        state.get("recipient_email") if hasattr(state, "get") else None
    ) or settings.briefing_recipient_email
    output_path = (
        state.get("output_path") if hasattr(state, "get") else None
    ) or settings.briefing_output_path

    if not ranked_leads:
        return SCHEDULER_AGENT_INSTRUCTION

    return (
        f"{SCHEDULER_AGENT_INSTRUCTION}\n\n"
        f"--- Delivery & SDR Configuration ---\n"
        f"- SDR Name: {sdr_profile.get('sdr_name')}\n"
        f"- Style Description: {sdr_profile.get('style_description')}\n"
        f"- Recipient Email: {recipient_email}\n"
        f"- Output HTML Path: {output_path}\n\n"
        f"--- Ranked Leads (from CRM Agent) ---\n"
        f"{json.dumps(ranked_leads, ensure_ascii=False, indent=2)}\n\n"
        f"--- Company Research (from Research Agent) ---\n"
        f"{json.dumps(company_research, ensure_ascii=False, indent=2)}\n\n"
        f"--- Email Drafts (from Writer Agent) ---\n"
        f"{json.dumps(email_drafts, ensure_ascii=False, indent=2)}\n\n"
        f"Execute now:\n"
        f"1. Call `create_followup_schedule(lead_name, email_subject, deal_value)` for every lead.\n"
        f"2. Call `generate_and_save_briefing(leads_data_json, sdr_name={json.dumps(sdr_profile.get('sdr_name', 'SDR'))}, "
        f"style_description={json.dumps(sdr_profile.get('style_description', ''))}, "
        f"output_path={json.dumps(str(output_path))})`.\n"
        f"3. Call `send_briefing_from_file(html_path=<returned html_path>, recipient_email={json.dumps(str(recipient_email))})`.\n"
        f"4. Return SchedulerAgentOutputSchema JSON."
    )


def create_scheduler_agent(
    model: Optional[str] = None,
    calendar_toolset: Optional[McpToolset] = None,
    gmail_toolset: Optional[McpToolset] = None,
) -> tuple[LlmAgent, list[McpToolset]]:
    """Create a Scheduler Agent wired to both Calendar and Gmail FastMCP servers."""
    resolved_model = build_adk_gemini_model(model)
    cal_ts = calendar_toolset or build_stdio_toolset("mcp_servers.calendar_server")
    gmail_ts = gmail_toolset or build_stdio_toolset("mcp_servers.gmail_server")
    agent = LlmAgent(
        name="scheduler_agent",
        description="Agent for scheduling Google Calendar follow-ups and delivering Daily Briefings via MCP.",
        model=resolved_model,
        instruction=_build_scheduler_instruction,
        tools=[cal_ts, gmail_ts],
        output_schema=SchedulerAgentOutputSchema,
        output_key="scheduler_result",
    )
    return agent, [cal_ts, gmail_ts]


scheduler_agent, scheduler_mcp_toolsets = create_scheduler_agent()
