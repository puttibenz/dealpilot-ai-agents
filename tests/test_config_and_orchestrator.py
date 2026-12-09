"""
Tests for Centralized Config, Model Uniformity, Hygiene, and SequentialAgent Orchestrator.
"""

from __future__ import annotations

from pathlib import Path

from google.adk.agents import SequentialAgent
from google.adk.tools.mcp_tool import McpToolset

from agents.orchestrator import create_orchestrator
from config import PROJECT_ROOT, get_settings


def test_centralized_model_config_and_override(monkeypatch):
    """Verify default model is gemini-3.5-flash-lite and ADK_MODEL overrides all 4 agents."""
    monkeypatch.delenv("ADK_MODEL", raising=False)
    monkeypatch.delenv("EVAL_JUDGE_MODEL", raising=False)
    settings = get_settings(load_env=False)
    assert settings.adk_model == "gemini-3.5-flash-lite"
    assert settings.eval_judge_model == "gemini-3.5-flash-lite"

    pipeline, toolsets = create_orchestrator()
    assert isinstance(pipeline, SequentialAgent)
    assert len(pipeline.sub_agents) == 4
    assert [a.name for a in pipeline.sub_agents] == [
        "crm_agent",
        "research_agent",
        "writer_agent",
        "scheduler_agent",
    ]
    assert all(a.canonical_model.model == "gemini-3.5-flash-lite" for a in pipeline.sub_agents)
    assert len(toolsets) == 4
    assert all(isinstance(ts, McpToolset) for ts in toolsets)

    monkeypatch.setenv("ADK_MODEL", "gemini-3.6-flash")
    custom_pipeline, _ = create_orchestrator()
    assert all(a.canonical_model.model == "gemini-3.6-flash" for a in custom_pipeline.sub_agents)


def test_repo_hygiene_no_personal_email_or_legacy_runners():
    """Ensure deprecated runners, invalid models, and personal emails are completely gone."""
    for legacy in ("run_day1.py", "run_day2.py", "run_day3.py", "run_day4.py"):
        assert not (PROJECT_ROOT / legacy).exists()

    assert (PROJECT_ROOT / ".dockerignore").exists()
    dockerfile_text = (PROJECT_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "USER appuser" in dockerfile_text

    req_text = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "google-generativeai" not in req_text
    assert "mcp" in req_text

    import re

    for py_path in PROJECT_ROOT.rglob("*.py"):
        if ".git" in py_path.parts or "tests" in py_path.parts:
            continue
        content = py_path.read_text(encoding="utf-8")
        assert "puttimej" not in content, f"Personal email leaked in {py_path}"
        assert not re.search(
            r"gemini-3\.5-flash(?!-lite)", content
        ), f"Deprecated model in {py_path}"
        assert "gemini-3.1-flash-lite" not in content, f"Mismatched model in {py_path}"

    readme_text = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "puttimej" not in readme_text
    assert "<repo-url>" not in readme_text
