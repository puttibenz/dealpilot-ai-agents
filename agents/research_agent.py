"""
Research Agent — Stage 2
Researches deduplicated target companies using an in-process DB-cached async function tool
with bounded concurrency (default) or the Web Search FastMCP stdio server (`use_mcp=True`).
Enforces fail-fast state preconditions and untrusted-data XML delimiters.
Zero import-time instantiation side effects.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import weakref
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools import ToolContext
from google.adk.tools.mcp_tool import McpToolset

from agents.callbacks import PipelineTelemetry, safe_state_dict
from config import build_adk_gemini_model, get_settings
from mcp_servers.factory import build_stdio_toolset
from models.schemas import (
    CompanyResearch,
    CompanyResearchSchema,
    ResearchAgentOutput,
    ResearchAgentOutputSchema,
)
from prompts.loader import load_prompt
from security.policies import wrap_untrusted_data
from tools.search_tools import research_company_profile
from utils.logging import log_warning

_MAX_RESEARCH_CONCURRENCY = 4
_LOOP_SEMAPHORES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _get_research_semaphore() -> asyncio.Semaphore:
    """Return a bounded concurrency semaphore (4) scoped to the active event loop."""
    loop = asyncio.get_running_loop()
    sem = _LOOP_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_MAX_RESEARCH_CONCURRENCY)
        _LOOP_SEMAPHORES[loop] = sem
    return sem


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def research_company_async(
    company_name: str,
    *,
    search_mode: str | None = None,
    db_session: Any = None,
) -> dict[str, Any]:
    """
    In-process async company intelligence tool:
    1. Checks DB TTL research cache (`services.research_cache.get_cached_research`).
    2. On cache miss, executes `tools.search_tools.research_company_profile` inside
       `asyncio.to_thread` bounded by `asyncio.Semaphore(4)`.
    3. Stores validated `CompanyResearch` back into the DB TTL cache.
    """
    cleaned = str(company_name or "").strip()
    if not cleaned:
        raise ValueError("company_name must not be empty.")

    settings = get_settings()

    # 1. Check DB TTL cache first (lazy import so standalone mode remains resilient)
    get_cached_fn = None
    set_cached_fn = None
    try:
        from services.research_cache import (
            get_cached_research,
            set_cached_research,
        )

        get_cached_fn = get_cached_research
        set_cached_fn = set_cached_research
    except ImportError:
        pass

    if get_cached_fn is not None:
        try:
            cached = await _maybe_await(get_cached_fn(cleaned, session=db_session))
            if cached is not None:
                cached_dict = (
                    cached.model_dump(mode="json")
                    if hasattr(cached, "model_dump")
                    else dict(cached)
                )
                cached_dict["search_mode"] = "cache"
                return CompanyResearch.model_validate(cached_dict).model_dump(mode="json")
        except Exception as exc:
            log_warning("Research cache lookup failed for '%s': %s", cleaned, exc)

    # 2. Live/fallback search under bounded concurrency
    semaphore = _get_research_semaphore()
    async with semaphore:
        raw_profile = await asyncio.to_thread(
            research_company_profile,
            cleaned,
            search_mode,
        )

    validated = CompanyResearch.model_validate(raw_profile)

    # 3. Store back into DB TTL cache
    if set_cached_fn is not None:
        try:
            await _maybe_await(
                set_cached_fn(
                    validated,
                    ttl_seconds=settings.research_cache_ttl_seconds,
                    session=db_session,
                )
            )
        except Exception as exc:
            log_warning("Research cache store failed for '%s': %s", cleaned, exc)

    return validated.model_dump(mode="json")


def _extract_ranked_companies(state: Any) -> list[str]:
    """Extract unique target company names normalized by `.lower().strip()`."""
    ranked = safe_state_dict(state, "ranked_leads")
    if not isinstance(ranked, dict):
        return []

    seen_keys: set[str] = set()
    companies: list[str] = []
    for item in ranked.get("ranked_leads", []) or []:
        lead = item.get("lead", {}) if isinstance(item, dict) else {}
        company = str(lead.get("company", "")).strip()
        norm_key = company.lower().strip()
        if norm_key and norm_key not in seen_keys:
            seen_keys.add(norm_key)
            companies.append(company)
    return companies


def _fail_fast_if_no_ranked_leads(callback_context: Any) -> None:
    """Fail fast before LLM invocation if upstream CRM ranked_leads is empty."""
    companies = _extract_ranked_companies(getattr(callback_context, "state", None))
    if not companies:
        raise ValueError(
            "Research Agent precondition failed: session.state['ranked_leads'] "
            "is missing or contains no target companies."
        )
    return None


def _build_research_instruction(readonly_context: ReadonlyContext) -> str:
    prompt = load_prompt("research_agent_prompt")
    companies = _extract_ranked_companies(readonly_context.state)
    if not companies:
        raise ValueError(
            "Research Agent precondition failed: session.state['ranked_leads'] "
            "is missing or contains no target companies."
        )

    wrapped_companies = wrap_untrusted_data(
        "crm_companies",
        json.dumps(companies, ensure_ascii=False),
    )
    return (
        f"{prompt.content}\n\n"
        f"Target Companies from CRM Stage (session.state['ranked_leads']):\n"
        f"{wrapped_companies}\n\n"
        f"Invoke `research_company` for EVERY target company listed above and return "
        f"a valid JSON object matching ResearchAgentOutput."
    )


def create_research_agent(
    model: str | None = None,
    toolset: McpToolset | None = None,
    *,
    use_mcp: bool = False,
    telemetry: PipelineTelemetry | None = None,
    db_session: Any = None,
    mcp_env_overrides: dict[str, str] | None = None,
) -> tuple[LlmAgent, McpToolset | None]:
    """
    Create a Research Agent using in-process cached async tool execution by default
    (`use_mcp=False`) or the Web Search FastMCP stdio server when `use_mcp=True`.
    """
    settings = get_settings()
    prompt = load_prompt("research_agent_prompt")
    if telemetry is not None:
        telemetry.record_prompt_hash(prompt.name, prompt.sha256)

    resolved_model_name = model or settings.research_model or settings.adk_model
    resolved_model = build_adk_gemini_model(resolved_model_name, temperature=0.1)

    mcp_toolset: McpToolset | None = None
    tools: list[Any]

    if use_mcp or toolset is not None:
        mcp_toolset = toolset or build_stdio_toolset(
            "mcp_servers.web_search_server",
            tool_filter=["research_company"],
            env_overrides=mcp_env_overrides,
        )
        tools = [mcp_toolset]
    else:

        async def research_company(
            company_name: str,
            tool_context: ToolContext | None = None,
        ) -> dict[str, Any]:
            """
            Research a target company for verified recent news, pain points, talking points,
            and sources using DB TTL caching and bounded live web search.
            """
            state_search_mode: str | None = None
            if tool_context is not None and getattr(tool_context, "state", None) is not None:
                raw_mode = tool_context.state.get("search_mode")
                if isinstance(raw_mode, str) and raw_mode.strip():
                    state_search_mode = raw_mode.strip().lower()

            if telemetry is not None:
                telemetry.record_tool_call("research_agent", "research_company")

            return await research_company_async(
                company_name,
                search_mode=state_search_mode,
                db_session=db_session,
            )

        tools = [research_company]

    before_callbacks: list[Any] = [_fail_fast_if_no_ranked_leads]
    if telemetry is not None:
        before_callbacks.append(telemetry.before_agent_callback)

    agent = LlmAgent(
        name="research_agent",
        description="Agent for searching live company news and analyzing business pain points.",
        model=resolved_model,
        instruction=_build_research_instruction,
        tools=tools,
        output_schema=ResearchAgentOutput,
        output_key="company_research",
        before_agent_callback=before_callbacks,
        after_agent_callback=(telemetry.after_agent_callback if telemetry is not None else None),
        before_model_callback=(telemetry.before_model_callback if telemetry is not None else None),
        after_model_callback=(telemetry.after_model_callback if telemetry is not None else None),
    )
    return agent, mcp_toolset


__all__ = [
    "CompanyResearch",
    "CompanyResearchSchema",
    "ResearchAgentOutput",
    "ResearchAgentOutputSchema",
    "create_research_agent",
    "research_company_async",
]
