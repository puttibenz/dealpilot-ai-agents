"""
CRM Agent — Agent 1
Fetches leads from CRM CSV and ranks them via the CRM FastMCP server.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.mcp_tool import McpToolset
from pydantic import BaseModel

from config import build_adk_gemini_model, get_settings
from mcp_servers.factory import build_stdio_toolset


class LeadSchema(BaseModel):
    id: str
    name: str
    company: str
    email: str
    deal_value: float
    deal_stage: str
    last_contact_date: str  # YYYY-MM-DD
    notes: Optional[str] = None


class RankedLeadSchema(BaseModel):
    lead: LeadSchema
    score: float
    score_reason: str
    priority: int


class CRMAgentOutputSchema(BaseModel):
    ranked_leads: List[RankedLeadSchema]


PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "crm_agent_prompt.txt"
CRM_AGENT_INSTRUCTION = PROMPT_PATH.read_text(encoding="utf-8")


def _build_crm_instruction(readonly_context: ReadonlyContext) -> str:
    settings = get_settings()
    state = readonly_context.state
    csv_path = state.get("csv_path") or settings.crm_csv_path
    top_n = state.get("top_n") or settings.default_top_n
    return (
        f"{CRM_AGENT_INSTRUCTION}\n\n"
        f"Pipeline Parameters:\n"
        f"- filepath: {csv_path}\n"
        f"- top_n: {top_n}\n"
        f"Call `fetch_and_rank_leads(filepath={json.dumps(str(csv_path))}, top_n={int(top_n)})` "
        f"and return the exact structured JSON matching CRMAgentOutputSchema."
    )


def create_crm_agent(
    model: Optional[str] = None,
    toolset: Optional[McpToolset] = None,
) -> tuple[LlmAgent, McpToolset]:
    """Create a CRM Agent wired to the CRM FastMCP server via ADK McpToolset."""
    resolved_model = build_adk_gemini_model(model)
    mcp_toolset = toolset or build_stdio_toolset("mcp_servers.crm_server")
    agent = LlmAgent(
        name="crm_agent",
        description="Agent for CRM lead retrieval, sanitization, and win-probability ranking via MCP.",
        model=resolved_model,
        instruction=_build_crm_instruction,
        tools=[mcp_toolset],
        output_schema=CRMAgentOutputSchema,
        output_key="ranked_leads",
    )
    return agent, mcp_toolset


crm_agent, crm_mcp_toolset = create_crm_agent()
