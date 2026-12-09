"""
DealPilot Orchestrator — ADK SequentialAgent
Connects all 4 agents (CRM -> Research -> Writer -> Scheduler) with shared session state and MCP toolsets.
"""

from __future__ import annotations

import warnings
from typing import Optional

from google.adk.agents import SequentialAgent
from google.adk.tools.mcp_tool import McpToolset

from agents.crm_agent import create_crm_agent
from agents.research_agent import create_research_agent
from agents.scheduler_agent import create_scheduler_agent
from agents.writer_agent import create_writer_agent
from config import get_settings

warnings.filterwarnings("ignore", category=DeprecationWarning)


def create_orchestrator(
    model: Optional[str] = None,
) -> tuple[SequentialAgent, list[McpToolset]]:
    """
    Construct a fresh SequentialAgent orchestrator and return (orchestrator, mcp_toolsets)
    so callers can reliably close all stdio MCP child processes after execution.
    """
    resolved_model = model or get_settings().adk_model

    crm_ag, crm_ts = create_crm_agent(model=resolved_model)
    research_ag, research_ts = create_research_agent(model=resolved_model)
    writer_ag = create_writer_agent(model=resolved_model)
    scheduler_ag, scheduler_ts_list = create_scheduler_agent(model=resolved_model)

    pipeline = SequentialAgent(
        name="dealpilot_orchestrator",
        description="End-to-end 4-agent DealPilot sales briefing pipeline (CRM -> Research -> Writer -> Scheduler).",
        sub_agents=[crm_ag, research_ag, writer_ag, scheduler_ag],
    )
    toolsets: list[McpToolset] = [crm_ts, research_ts, *scheduler_ts_list]
    return pipeline, toolsets


orchestrator, orchestrator_toolsets = create_orchestrator()
root_agent = orchestrator
