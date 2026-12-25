"""DealPilot Agents Package — Pure factory exports with zero import-time side effects."""

from agents.briefing_stage import create_briefing_stage
from agents.callbacks import PipelineTelemetry, safe_state_dict, writer_guardrail_callback
from agents.crm_stage import create_crm_stage
from agents.orchestrator import create_orchestrator
from agents.research_agent import create_research_agent
from agents.writer_agent import create_writer_agent

__all__ = [
    "PipelineTelemetry",
    "create_briefing_stage",
    "create_crm_stage",
    "create_orchestrator",
    "create_research_agent",
    "create_writer_agent",
    "safe_state_dict",
    "writer_guardrail_callback",
]
