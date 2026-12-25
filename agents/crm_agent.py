"""
CRM Agent — Stage 1 Factory & Schema Re-Exports.
Defaults to the zero-LLM DeterministicCRMStage; optionally constructs a legacy
MCP-backed LlmAgent when `use_mcp=True` is explicitly requested.
Zero import-time instantiation side effects.
"""

from __future__ import annotations

import json
from typing import Any

from google.adk.agents import BaseAgent, LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.mcp_tool import McpToolset

from agents.callbacks import PipelineTelemetry
from agents.crm_stage import DeterministicCRMStage, create_crm_stage
from config import build_adk_gemini_model, get_settings
from mcp_servers.factory import build_stdio_toolset
from models.schemas import (
    CRMAgentOutput,
    CRMAgentOutputSchema,
    Lead,
    LeadSchema,
    RankedLead,
    RankedLeadSchema,
)
from prompts.loader import load_prompt


def _build_legacy_crm_instruction(readonly_context: ReadonlyContext) -> str:
    settings = get_settings()
    prompt = load_prompt("crm_agent_prompt")
    state = readonly_context.state
    csv_path = state.get("csv_path") or settings.crm_csv_path
    top_n = state.get("top_n") or settings.default_top_n
    return (
        f"{prompt.content}\n\n"
        f"Pipeline Parameters:\n"
        f"- filepath: {csv_path}\n"
        f"- top_n: {top_n}\n"
        f"Call `fetch_and_rank_leads(filepath={json.dumps(str(csv_path))}, top_n={int(top_n)})` "
        f"and return the exact structured JSON matching CRMAgentOutput."
    )


def create_crm_agent(
    model: str | None = None,
    toolset: McpToolset | None = None,
    *,
    use_mcp: bool = False,
    telemetry: PipelineTelemetry | None = None,
    db_session: Any = None,
    crm_repository: Any = None,
    csv_path: str | None = None,
    top_n: int | None = None,
    mcp_env_overrides: dict[str, str] | None = None,
) -> tuple[BaseAgent, McpToolset | None]:
    """
    Create Stage 1 CRM agent.

    By default (`use_mcp=False` and `toolset is None`), returns a zero-LLM
    `(DeterministicCRMStage, None)`. When `use_mcp=True` or an explicit `toolset`
    is provided, constructs an LlmAgent wired to `mcp_servers.crm_server`.
    """
    if not use_mcp and toolset is None:
        stage = create_crm_stage(
            db_session=db_session,
            crm_repository=crm_repository,
            csv_path=csv_path,
            top_n=top_n,
            telemetry=telemetry,
        )
        return stage, None

    prompt = load_prompt("crm_agent_prompt")
    if telemetry is not None:
        telemetry.record_prompt_hash(prompt.name, prompt.sha256)

    resolved_model = build_adk_gemini_model(model, temperature=0.0)
    mcp_toolset = toolset or build_stdio_toolset(
        "mcp_servers.crm_server",
        tool_filter=["fetch_and_rank_leads"],
        env_overrides=mcp_env_overrides,
    )
    agent = LlmAgent(
        name="crm_agent",
        description="Agent for CRM lead retrieval, sanitization, and priority ranking via MCP.",
        model=resolved_model,
        instruction=_build_legacy_crm_instruction,
        tools=[mcp_toolset],
        output_schema=CRMAgentOutput,
        output_key="ranked_leads",
        before_agent_callback=(telemetry.before_agent_callback if telemetry is not None else None),
        after_agent_callback=(telemetry.after_agent_callback if telemetry is not None else None),
        before_model_callback=(telemetry.before_model_callback if telemetry is not None else None),
        after_model_callback=(telemetry.after_model_callback if telemetry is not None else None),
    )
    return agent, mcp_toolset


__all__ = [
    "CRMAgentOutput",
    "CRMAgentOutputSchema",
    "DeterministicCRMStage",
    "Lead",
    "LeadSchema",
    "RankedLead",
    "RankedLeadSchema",
    "create_crm_agent",
    "create_crm_stage",
]
