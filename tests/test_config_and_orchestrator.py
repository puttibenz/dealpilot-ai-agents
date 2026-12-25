"""
Tests for Centralized Pydantic Settings, Fail-Closed Prod Rules, Prompt Loader,
Lazy Agent Imports, and Hybrid Deterministic SequentialAgent Orchestrator.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from google.adk.agents import LlmAgent, SequentialAgent
from google.adk.tools.mcp_tool import McpToolset
from pydantic import SecretStr, ValidationError

import agents.agent as adk_entry
import config
from agents.briefing_stage import DeterministicBriefingStage
from agents.crm_stage import DeterministicCRMStage
from agents.orchestrator import create_orchestrator
from config import (
    DEFAULT_DATABASE_URL,
    DEFAULT_INSECURE_SESSION_SECRET_KEY,
    PROJECT_ROOT,
    Settings,
    build_adk_gemini_model,
    clear_settings_cache,
    get_settings,
)
from mcp_servers.factory import close_toolsets
from prompts.loader import clear_prompt_cache, load_prompt
from security.secret_manager import SecretManagerError

_EXCLUDED_RGLOB_PARTS = frozenset(
    {".venv", "venv", ".git", "__pycache__", "build", "dist", "tests"}
)


def test_settings_defaults_validation_and_secret_non_leakage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify pydantic-settings validation, SecretStr non-leakage in repr/str, and GEMINI fallback."""
    fake_gemini_key = "AIza" + "SyFallbackSecret123456789012345"
    fake_tavily_key = "tvly" + "-secret-token-value-12345"
    fake_hubspot_key = "pat" + "-na1-secret-token-value"
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", f"  {fake_gemini_key}  ")
    monkeypatch.setenv("TAVILY_API_KEY", f"  {fake_tavily_key}  ")
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", fake_hubspot_key)
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", "fernet-secret-placeholder")
    monkeypatch.setenv("APP_ENV", "DEV")
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setenv("RESEARCH_MODEL", "   ")
    monkeypatch.setenv("WRITER_MODEL", "gemini-3.6-flash")

    env_before = dict(os.environ)
    settings = get_settings(load_env=False, use_cache=False)

    # Zero os.environ mutation even when falling back from GEMINI_API_KEY
    assert dict(os.environ) == env_before
    assert "GOOGLE_API_KEY" not in os.environ

    assert settings.app_env == "dev"
    assert settings.log_level == "DEBUG"
    assert settings.adk_model == "gemini-3.5-flash-lite"
    assert settings.eval_judge_model == "gemini-3.6-flash"
    assert settings.research_model is None
    assert settings.writer_model == "gemini-3.6-flash"
    assert settings.database_url_value == DEFAULT_DATABASE_URL
    assert settings.google_api_key_value == fake_gemini_key
    assert settings.tavily_api_key_value == fake_tavily_key
    assert settings.hubspot_access_token_value == fake_hubspot_key
    assert settings.token_encryption_key_value == "fernet-secret-placeholder"

    # SecretStr non-leakage in repr() and str()
    rendered = f"{settings!r}\n{settings}"
    assert fake_gemini_key not in rendered
    assert fake_tavily_key not in rendered
    assert fake_hubspot_key not in rendered
    assert "fernet-secret-placeholder" not in rendered
    assert DEFAULT_INSECURE_SESSION_SECRET_KEY not in rendered

    # Invalid numeric/enum bounds raise ValidationError
    with pytest.raises(ValidationError):
        Settings(_env_file=None, adk_max_tokens=16)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, default_top_n=0)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, max_llm_calls=0)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, max_run_cost_usd=-0.5)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, search_mode="invalid_mode")  # type: ignore[call-arg,arg-type]


def test_allowed_briefing_domains_parsing() -> None:
    """Verify CSV, JSON array, iterable, empty, and invalid inputs for allowed_briefing_domains."""
    csv_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        allowed_briefing_domains=" @Acme.com, example.org , , @Sales.IO ",  # type: ignore[arg-type]
    )
    assert csv_settings.allowed_briefing_domains == ["acme.com", "example.org", "sales.io"]

    json_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        allowed_briefing_domains='["@Corp.NET", "team.co"]',  # type: ignore[arg-type]
    )
    assert json_settings.allowed_briefing_domains == ["corp.net", "team.co"]

    list_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        allowed_briefing_domains=["@Alpha.DEV", ""],
    )
    assert list_settings.allowed_briefing_domains == ["alpha.dev"]

    empty_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        allowed_briefing_domains="",  # type: ignore[arg-type]
    )
    assert empty_settings.allowed_briefing_domains == []

    with pytest.raises(ValidationError):
        Settings(_env_file=None, allowed_briefing_domains="[not-valid-json")  # type: ignore[call-arg,arg-type]

    with pytest.raises(ValidationError):
        Settings(_env_file=None, allowed_briefing_domains=12345)  # type: ignore[call-arg,arg-type]


def _valid_prod_kwargs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "app_env": "prod",
        "search_mode": "live",
        "integration_mode": "live",
        "enable_pii_masking": True,
        "allow_interactive_oauth": False,
        "allowed_briefing_domains": ["company.com"],
        "session_secret_key": SecretStr("super-strong-prod-session-secret-0123456789"),
    }
    base.update(overrides)
    return base


def test_prod_fail_closed_validation_rules() -> None:
    """Verify every APP_ENV='prod' fail-closed guardrail and automatic JSON logging."""
    prod_ok = Settings(_env_file=None, **_valid_prod_kwargs())  # type: ignore[call-arg]
    assert prod_ok.app_env == "prod"
    assert prod_ok.log_json is True

    # 1. Forbids mock search_mode
    with pytest.raises(ValidationError, match="SEARCH_MODE='mock'"):
        Settings(_env_file=None, **_valid_prod_kwargs(search_mode="mock"))  # type: ignore[call-arg]

    # 2. Forbids mock integration_mode
    with pytest.raises(ValidationError, match="INTEGRATION_MODE='mock'"):
        Settings(_env_file=None, **_valid_prod_kwargs(integration_mode="mock"))  # type: ignore[call-arg]

    # 3. Forbids enable_pii_masking=False
    with pytest.raises(ValidationError, match="ENABLE_PII_MASKING=false"):
        Settings(_env_file=None, **_valid_prod_kwargs(enable_pii_masking=False))  # type: ignore[call-arg]

    # 4. Forbids allow_interactive_oauth=True
    with pytest.raises(ValidationError, match="ALLOW_INTERACTIVE_OAUTH=true"):
        Settings(_env_file=None, **_valid_prod_kwargs(allow_interactive_oauth=True))  # type: ignore[call-arg]

    # 5. Forbids empty allowed_briefing_domains
    with pytest.raises(ValidationError, match="ALLOWED_BRIEFING_DOMAINS"):
        Settings(_env_file=None, **_valid_prod_kwargs(allowed_briefing_domains=[]))  # type: ignore[call-arg]

    # 6. Forbids default dev session_secret_key (or empty)
    with pytest.raises(ValidationError, match="SESSION_SECRET_KEY"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            **_valid_prod_kwargs(session_secret_key=SecretStr(DEFAULT_INSECURE_SESSION_SECRET_KEY)),
        )

    # Empty SESSION_SECRET_KEY in dev falls back cleanly to dev default (never breaks /login)
    dev_empty_session = Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="dev",
        session_secret_key=SecretStr(""),
    )
    assert dev_empty_session.session_secret_key_value == DEFAULT_INSECURE_SESSION_SECRET_KEY


def test_settings_secret_manager_loading_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify USE_SECRET_MANAGER loads missing secrets and fails closed on required secret failure."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    secret_map = {
        "google-api-key": "AIza" + "FromSecretManager123456789012345",
        "tavily-api-key": "tvly" + "-from-secret-manager-12345",
        "hubspot-access-token": "pat" + "-na1-from-secret-manager",
        "database-url": "postgresql://u:p@db/dealpilot",
        "token-encryption-key": "tok-key-from-sm",
        "session-secret-key": "strong-prod-session-key-from-sm",
    }

    def _fake_get_secret(
        secret_id: str, *, use_secret_manager: bool = False, project_id: str | None = None
    ) -> str:
        assert use_secret_manager is True
        assert project_id == "demo-gcp-proj"
        return secret_map[secret_id]

    with patch("config.get_secret", side_effect=_fake_get_secret):
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            app_env="prod",
            use_secret_manager=True,
            google_cloud_project="demo-gcp-proj",
            crm_backend="hubspot",
            search_mode="live",
            integration_mode="live",
            allowed_briefing_domains=["acme.com"],
        )
    assert settings.google_api_key_value == secret_map["google-api-key"]
    assert settings.tavily_api_key_value == secret_map["tavily-api-key"]
    assert settings.hubspot_access_token_value == secret_map["hubspot-access-token"]
    assert settings.database_url_value == secret_map["database-url"]
    assert settings.session_secret_key_value == secret_map["session-secret-key"]

    # Optional tavily failure logs warning while required google-api-key fails closed
    with patch("config.get_secret", side_effect=SecretManagerError("RPC down")):
        with pytest.raises(SecretManagerError, match="RPC down"):
            Settings(
                _env_file=None,  # type: ignore[call-arg]
                use_secret_manager=True,
                google_cloud_project="demo-gcp-proj",
            )


def test_estimate_cost_usd_known_and_unknown_model_warning() -> None:
    """Verify exact cost calculation and warning log on unknown model fallback."""
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    # Known model (with 'models/' prefix normalized)
    known = settings.estimate_cost_usd("models/gemini-3.5-flash-lite", 1_000_000, 1_000_000)
    assert known == 2.8

    # Unknown model triggers warning and uses fallback rates
    with patch("config.log_warning") as mock_warn:
        unknown = settings.estimate_cost_usd("gemini-unknown-999", 500_000, 200_000)
    assert mock_warn.called
    assert unknown == round(0.5 * 0.30 + 0.2 * 2.50, 6)


def test_get_settings_caching_and_no_env_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify get_settings caches instances, clears cleanly, and never mutates os.environ."""
    monkeypatch.setenv("ADK_MODEL", "gemini-3.5-flash-lite")
    env_snapshot = dict(os.environ)

    first = get_settings()
    second = get_settings()
    assert first is second
    assert dict(os.environ) == env_snapshot

    monkeypatch.setenv("ADK_MODEL", "gemini-3.6-flash")
    # Cached until clear_settings_cache() is called
    assert get_settings().adk_model == "gemini-3.5-flash-lite"

    clear_settings_cache()
    refreshed = get_settings()
    assert refreshed is not first
    assert refreshed.adk_model == "gemini-3.6-flash"


@pytest.mark.asyncio
async def test_build_adk_gemini_model_api_key_and_vertex(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify build_adk_gemini_model configures API key, Vertex AI, and default GenerateContentConfig."""
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza" + "TestKey1234567890123456789012")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "false")
    clear_settings_cache()

    model_api = build_adk_gemini_model(
        "gemini-3.5-flash-lite", temperature=0.2, max_output_tokens=1024
    )
    assert model_api.model == "gemini-3.5-flash-lite"
    assert model_api.default_generate_content_config.max_output_tokens == 1024
    assert model_api.default_generate_content_config.temperature == 0.2

    # Exercise ConfiguredGemini.generate_content_async default config propagation
    fake_req = MagicMock()
    fake_req.config = None

    async def _fake_super_gen(self: Any, llm_request: Any, stream: bool = False):
        yield llm_request

    from google.adk.models.google_llm import Gemini

    with patch.object(Gemini, "generate_content_async", _fake_super_gen):
        items = [r async for r in model_api.generate_content_async(fake_req)]
    assert len(items) == 1
    assert items[0].config.max_output_tokens == 1024
    assert items[0].config.temperature == 0.2

    # Vertex AI path
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "my-gcp-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "asia-southeast1")
    clear_settings_cache()
    model_vertex = build_adk_gemini_model()
    assert model_vertex.model == "gemini-3.5-flash-lite"


def test_lazy_import_of_agents_creates_zero_agents_or_toolsets() -> None:
    """Verify importing `agents` and `agents.agent` creates 0 agents and 0 McpToolsets."""
    probe = (
        "import agents, agents.agent, agents.orchestrator; "
        "assert agents.agent._ROOT_AGENT is None, 'root_agent was eagerly constructed!'; "
        "print('LAZY_OK')"
    )
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", probe],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert "LAZY_OK" in proc.stdout

    # Accessing unknown attribute raises AttributeError
    with pytest.raises(AttributeError):
        _ = adk_entry.nonexistent_symbol

    # Lazy get_root_agent builds and caches SequentialAgent
    adk_entry._ROOT_AGENT = None
    root = adk_entry.root_agent
    assert isinstance(root, SequentialAgent)
    assert adk_entry.get_root_agent() is root
    adk_entry._ROOT_AGENT = None


@pytest.mark.asyncio
async def test_create_orchestrator_hybrid_default_and_mcp_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify create_orchestrator(use_mcp=False) returns 4 hybrid stages with toolsets=[]."""
    monkeypatch.delenv("ADK_MODEL", raising=False)
    clear_settings_cache()

    pipeline, toolsets = create_orchestrator(use_mcp=False)
    assert isinstance(pipeline, SequentialAgent)
    assert toolsets == []
    assert len(pipeline.sub_agents) == 4
    assert [a.name for a in pipeline.sub_agents] == [
        "crm_agent",
        "research_agent",
        "writer_agent",
        "scheduler_agent",
    ]
    assert isinstance(pipeline.sub_agents[0], DeterministicCRMStage)
    assert isinstance(pipeline.sub_agents[1], LlmAgent)
    assert isinstance(pipeline.sub_agents[2], LlmAgent)
    assert isinstance(pipeline.sub_agents[3], DeterministicBriefingStage)
    assert pipeline.sub_agents[1].canonical_model.model == "gemini-3.5-flash-lite"
    assert pipeline.sub_agents[2].canonical_model.model == "gemini-3.5-flash-lite"

    # Model override applies to both LLM sub-agents
    custom_pipeline, custom_toolsets = create_orchestrator(model="gemini-3.6-flash", use_mcp=False)
    assert custom_toolsets == []
    assert isinstance(custom_pipeline.sub_agents[1], LlmAgent)
    assert isinstance(custom_pipeline.sub_agents[2], LlmAgent)
    assert custom_pipeline.sub_agents[1].canonical_model.model == "gemini-3.6-flash"
    assert custom_pipeline.sub_agents[2].canonical_model.model == "gemini-3.6-flash"

    # use_mcp=True attaches ONLY the pruned web_search MCP toolset
    mcp_pipeline, mcp_toolsets = create_orchestrator(use_mcp=True)
    try:
        assert len(mcp_pipeline.sub_agents) == 4
        assert len(mcp_toolsets) == 1
        assert isinstance(mcp_toolsets[0], McpToolset)
    finally:
        await close_toolsets(mcp_toolsets)


def test_prompt_loader_versioning_caching_and_safety() -> None:
    """Verify prompts/loader.py parses version headers, computes sha256, and rejects traversal."""
    clear_prompt_cache()
    tpl = load_prompt("writer_agent_prompt")
    assert tpl.name == "writer_agent_prompt"
    assert len(tpl.sha256) == 64
    assert tpl.content
    assert load_prompt("writer_agent_prompt") is tpl
    assert load_prompt("writer_agent_prompt.txt") == tpl

    with pytest.raises(ValueError, match="Invalid prompt template name"):
        load_prompt("../config")

    with pytest.raises(FileNotFoundError):
        load_prompt("nonexistent_prompt_xyz")


def test_repo_hygiene_no_personal_email_or_legacy_runners() -> None:
    """Ensure deprecated runners, invalid models, and personal emails are absent across repo."""
    for legacy in ("run_day1.py", "run_day2.py", "run_day3.py", "run_day4.py"):
        assert not (PROJECT_ROOT / legacy).exists()

    assert (PROJECT_ROOT / ".dockerignore").exists()
    dockerfile_text = (PROJECT_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "USER appuser" in dockerfile_text

    req_text = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "google-generativeai" not in req_text
    assert "mcp" in req_text

    for py_path in PROJECT_ROOT.rglob("*.py"):
        if any(part in _EXCLUDED_RGLOB_PARTS for part in py_path.parts):
            continue
        content = py_path.read_text(encoding="utf-8")
        assert "puttimej" not in content, f"Personal email leaked in {py_path}"
        assert not re.search(r"gemini-3\.5-flash(?!-lite)", content), (
            f"Deprecated model in {py_path}"
        )
        assert "gemini-3.1-flash-lite" not in content, f"Mismatched model in {py_path}"

    readme_text = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "puttimej" not in readme_text
    assert "<repo-url>" not in readme_text
    assert config.PROJECT_ROOT == PROJECT_ROOT
