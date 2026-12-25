"""
ADK CLI Entry Point (`adk run agents` / `adk web`).
Lazily instantiates `root_agent` only when explicitly accessed, avoiding import-time
side effects during light imports, unit tests, and worker startup.
"""

from __future__ import annotations

from typing import Any

from google.adk.agents import SequentialAgent

from agents.orchestrator import create_orchestrator

_ROOT_AGENT: SequentialAgent | None = None


def get_root_agent(*, force_rebuild: bool = False) -> SequentialAgent:
    """Return the lazily constructed DealPilot SequentialAgent orchestrator."""
    global _ROOT_AGENT
    if _ROOT_AGENT is None or force_rebuild:
        pipeline, _ = create_orchestrator()
        _ROOT_AGENT = pipeline
    return _ROOT_AGENT


def __getattr__(name: str) -> Any:
    if name in {"root_agent", "orchestrator"}:
        return get_root_agent()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["get_root_agent"]
