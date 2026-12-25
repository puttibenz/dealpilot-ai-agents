"""
Scheduler Agent — Stage 4 Factory & Schema Re-Exports.
Defaults to the zero-LLM DeterministicBriefingStage; optionally constructs a legacy
MCP-backed LlmAgent when `use_mcp=True` is explicitly requested (strictly restricted to
calendar scheduling + briefing generation/delivery; never arbitrary send_email).
Zero import-time instantiation side effects.
"""

from __future__ import annotations

import json
from typing import Any

from google.adk.agents import BaseAgent, LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.mcp_tool import McpToolset

from agents.briefing_stage import DeterministicBriefingStage, create_briefing_stage
from agents.callbacks import PipelineTelemetry, safe_state_dict
from agents.writer_agent import load_sdr_style
from config import build_adk_gemini_model, get_settings
from mcp_servers.factory import build_stdio_toolset
from models.schemas import (
    CalendarEvent,
    CalendarEventSchema,
    SchedulerAgentOutput,
    SchedulerAgentOutputSchema,
)
from prompts.loader import load_prompt


def _build_legacy_scheduler_instruction(readonly_context: ReadonlyContext) -> str:
    settings = get_settings()
    prompt = load_prompt("scheduler_agent_prompt")
    state = readonly_context.state

    ranked_leads = safe_state_dict(state, "ranked_leads") or {}
    company_research = safe_state_dict(state, "company_research") or {}
    email_drafts = safe_state_dict(state, "email_drafts") or {}
    sdr_profile = safe_state_dict(state, "sdr_profile")

    if not isinstance(sdr_profile, dict):
        sdr_id = (state.get("sdr_id") if hasattr(state, "get") else None) or settings.default_sdr_id
        sdr_profile = load_sdr_style(str(sdr_id))

    recipient_email = (
        state.get("recipient_email") if hasattr(state, "get") else None
    ) or settings.briefing_recipient_email
    output_path = (
        state.get("output_path") if hasattr(state, "get") else None
    ) or settings.briefing_output_path

    if not ranked_leads:
        raise ValueError(
            "Scheduler Agent precondition failed: session.state['ranked_leads'] is missing."
        )

    return (
        f"{prompt.content}\n\n"
        f"--- Delivery & SDR Configuration ---\n"
        f"- SDR Name: {sdr_profile.get('sdr_name')}\n"
        f"- Style Description: {sdr_profile.get('style_description')}\n"
        f"- Recipient Email: {recipient_email}\n"
        f"- Output HTML Path: {output_path}\n\n"
        f"--- Ranked Leads ---\n"
        f"{json.dumps(ranked_leads, ensure_ascii=False, indent=2)}\n\n"
        f"--- Company Research ---\n"
        f"{json.dumps(company_research, ensure_ascii=False, indent=2)}\n\n"
        f"--- Email Drafts ---\n"
        f"{json.dumps(email_drafts, ensure_ascii=False, indent=2)}\n\n"
        f"Return valid JSON matching SchedulerAgentOutput."
    )


def create_scheduler_agent(
    model: str | None = None,
    calendar_toolset: McpToolset | None = None,
    gmail_toolset: McpToolset | None = None,
    *,
    use_mcp: bool = False,
    telemetry: PipelineTelemetry | None = None,
    db_session: Any = None,
    artifact_store: Any = None,
    mcp_env_overrides: dict[str, str] | None = None,
) -> tuple[BaseAgent, list[McpToolset]]:
    """
    Create Stage 4 Scheduler/Briefing agent.

    By default (`use_mcp=False` and no explicit toolsets), returns a zero-LLM
    `(DeterministicBriefingStage, [])`. When `use_mcp=True` or explicit toolsets are
    supplied, wires a legacy LlmAgent to Calendar & Gmail FastMCP servers.
    """
    if not use_mcp and calendar_toolset is None and gmail_toolset is None:
        stage = create_briefing_stage(
            db_session=db_session,
            artifact_store=artifact_store,
            telemetry=telemetry,
        )
        return stage, []

    prompt = load_prompt("scheduler_agent_prompt")
    if telemetry is not None:
        telemetry.record_prompt_hash(prompt.name, prompt.sha256)

    resolved_model = build_adk_gemini_model(model, temperature=0.0)
    cal_ts = calendar_toolset or build_stdio_toolset(
        "mcp_servers.calendar_server",
        tool_filter=["create_followup_schedule"],
        env_overrides=mcp_env_overrides,
    )
    gmail_ts = gmail_toolset or build_stdio_toolset(
        "mcp_servers.gmail_server",
        tool_filter=["generate_and_save_briefing", "send_briefing_from_file"],
        env_overrides=mcp_env_overrides,
    )
    agent = LlmAgent(
        name="scheduler_agent",
        description="Agent for scheduling follow-ups and delivering Daily Briefings via MCP.",
        model=resolved_model,
        instruction=_build_legacy_scheduler_instruction,
        tools=[cal_ts, gmail_ts],
        output_schema=SchedulerAgentOutput,
        output_key="scheduler_result",
        before_agent_callback=(telemetry.before_agent_callback if telemetry is not None else None),
        after_agent_callback=(telemetry.after_agent_callback if telemetry is not None else None),
        before_model_callback=(telemetry.before_model_callback if telemetry is not None else None),
        after_model_callback=(telemetry.after_model_callback if telemetry is not None else None),
    )
    return agent, [cal_ts, gmail_ts]


__all__ = [
    "CalendarEvent",
    "CalendarEventSchema",
    "DeterministicBriefingStage",
    "SchedulerAgentOutput",
    "SchedulerAgentOutputSchema",
    "create_briefing_stage",
    "create_scheduler_agent",
]
