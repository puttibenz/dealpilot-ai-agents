"""
Research Agent — Agent 2
Researches prospect companies via the Web Search FastMCP server (Tavily / ddgs / mock fallback).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.mcp_tool import McpToolset
from pydantic import BaseModel, Field

from config import build_adk_gemini_model
from mcp_servers.factory import build_stdio_toolset


class CompanyResearchSchema(BaseModel):
    company: str = Field(description="Name of the company researched")
    recent_news: List[str] = Field(
        description="List of recent news highlights for the company, max 3 items"
    )
    pain_points: List[str] = Field(
        description="List of business challenges or pain points faced by the company"
    )
    talking_points: List[str] = Field(
        description="List of engaging conversation starters for the SDR"
    )
    sources: List[str] = Field(description="List of news/information sources")
    search_mode: str = Field(
        default="auto",
        description="Source mode used by Web Search MCP (tavily, ddgs, or mock)",
    )


class ResearchAgentOutputSchema(BaseModel):
    research_results: List[CompanyResearchSchema] = Field(
        description="List of research results and analysis for all target companies"
    )


PROMPT_PATH = (
    Path(__file__).resolve().parent.parent / "prompts" / "research_agent_prompt.txt"
)
RESEARCH_AGENT_INSTRUCTION = PROMPT_PATH.read_text(encoding="utf-8")


def _extract_ranked_companies(state: object) -> list[str]:
    ranked = state.get("ranked_leads") if hasattr(state, "get") else None
    if isinstance(ranked, str):
        try:
            ranked = json.loads(ranked)
        except json.JSONDecodeError:
            ranked = None
    if not isinstance(ranked, dict):
        return []
    companies: list[str] = []
    for item in ranked.get("ranked_leads", []):
        lead = item.get("lead", {}) if isinstance(item, dict) else {}
        company = str(lead.get("company", "")).strip()
        if company and company not in companies:
            companies.append(company)
    return companies


def _build_research_instruction(readonly_context: ReadonlyContext) -> str:
    companies = _extract_ranked_companies(readonly_context.state)
    if companies:
        company_block = json.dumps(companies, ensure_ascii=False)
        return (
            f"{RESEARCH_AGENT_INSTRUCTION}\n\n"
            f"Target Companies from CRM Agent (session.state['ranked_leads']):\n"
            f"{company_block}\n"
            f"Call `research_company` via MCP for EVERY company listed above and return ResearchAgentOutputSchema."
        )
    return RESEARCH_AGENT_INSTRUCTION


def create_research_agent(
    model: Optional[str] = None,
    toolset: Optional[McpToolset] = None,
) -> tuple[LlmAgent, McpToolset]:
    """Create a Research Agent wired to the Web Search FastMCP server via ADK McpToolset."""
    resolved_model = build_adk_gemini_model(model)
    mcp_toolset = toolset or build_stdio_toolset("mcp_servers.web_search_server")
    agent = LlmAgent(
        name="research_agent",
        description="Agent for searching live news and analyzing business pain points via Web Search MCP.",
        model=resolved_model,
        instruction=_build_research_instruction,
        tools=[mcp_toolset],
        output_schema=ResearchAgentOutputSchema,
        output_key="company_research",
    )
    return agent, mcp_toolset


research_agent, research_mcp_toolset = create_research_agent()
