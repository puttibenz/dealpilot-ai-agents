"""ADK CLI Entry Point (`adk run agents` / `adk web`)."""

from agents.orchestrator import orchestrator, root_agent

__all__ = ["root_agent", "orchestrator"]
