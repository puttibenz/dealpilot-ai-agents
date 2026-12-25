"""
DealPilot Orchestrator — Hybrid Deterministic ADK SequentialAgent
Wires Stage 1 (DeterministicCRMStage, 0 LLM) -> Stage 2 (ResearchAgent, LLM + cached search)
-> Stage 3 (WriterAgent, LLM + guardrails) -> Stage 4 (DeterministicBriefingStage, 0 LLM + HITL).
Zero import-time instantiation side effects and zero global warning suppression.
"""

from __future__ import annotations

from typing import Any

from google.adk.agents import BaseAgent, SequentialAgent
from google.adk.tools.mcp_tool import McpToolset

from agents.briefing_stage import create_briefing_stage
from agents.callbacks import PipelineTelemetry
from agents.crm_stage import create_crm_stage
from agents.research_agent import create_research_agent
from agents.writer_agent import create_writer_agent
from config import get_settings


def create_orchestrator(
    model: str | None = None,
    *,
    use_mcp: bool = False,
    telemetry: PipelineTelemetry | None = None,
    db_session: Any = None,
    crm_repository: Any = None,
    artifact_store: Any = None,
    research_agent_override: BaseAgent | None = None,
    writer_agent_override: BaseAgent | None = None,
    mcp_env_overrides: dict[str, str] | None = None,
) -> tuple[SequentialAgent, list[McpToolset]]:
    """
    Construct a fresh Hybrid Deterministic SequentialAgent orchestrator and return
    `(orchestrator, mcp_toolsets)`.

    When `use_mcp=False` (production default), executes entirely in-process (1 Python
    process total) and returns `toolsets=[]`. When `use_mcp=True`, wires ResearchAgent
    to the pruned Web Search FastMCP stdio server and returns its toolset for cleanup.
    """
    settings = get_settings()
    resolved_model = model or settings.adk_model
    toolsets: list[McpToolset] = []

    crm_stage = create_crm_stage(
        db_session=db_session,
        crm_repository=crm_repository,
        telemetry=telemetry,
    )

    if research_agent_override is not None:
        research_ag: BaseAgent = research_agent_override
    else:
        research_model = model if model is not None else (settings.research_model or resolved_model)
        research_ag, research_ts = create_research_agent(
            model=research_model,
            use_mcp=use_mcp,
            telemetry=telemetry,
            db_session=db_session,
            mcp_env_overrides=mcp_env_overrides,
        )
        if research_ts is not None:
            toolsets.append(research_ts)

    if writer_agent_override is not None:
        writer_ag: BaseAgent = writer_agent_override
    else:
        writer_model = model if model is not None else (settings.writer_model or resolved_model)
        writer_ag = create_writer_agent(
            model=writer_model,
            telemetry=telemetry,
        )

    briefing_stage = create_briefing_stage(
        db_session=db_session,
        artifact_store=artifact_store,
        telemetry=telemetry,
    )

    pipeline = SequentialAgent(
        name="dealpilot_orchestrator",
        description=(
            "End-to-end 4-stage Hybrid Deterministic DealPilot sales briefing pipeline "
            "(DeterministicCRM -> Research -> Writer -> DeterministicBriefing)."
        ),
        sub_agents=[crm_stage, research_ag, writer_ag, briefing_stage],
    )
    return pipeline, toolsets


__all__ = ["create_orchestrator"]
