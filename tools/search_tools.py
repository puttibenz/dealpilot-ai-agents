"""
Search Tools — Live Web Search (Tavily / DuckDuckGo ddgs) with bounded LRU caching,
pooled HTTP client + tenacity retries, prompt-injection sanitization, and fail-closed
live/prod enforcement.
All logging writes strictly to stderr for MCP stdio safety.
"""

from __future__ import annotations

import copy
import os
import threading
import time
from collections import OrderedDict
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from config import get_settings
from models.schemas import CompanyResearch, IntegrationError
from security.policies import sanitize_untrusted_text
from services.mock_fixtures import MOCK_COMPANY_DATABASE, lookup_mock_company
from utils.logging import log_info, log_warning

_CACHE_LOCK = threading.Lock()
_SEARCH_CACHE: OrderedDict[tuple[str, str], tuple[float, dict[str, Any]]] = OrderedDict()
_SEARCH_CACHE_MAX_SIZE = 256
_CACHE_TTL_SECONDS = 900.0

_HTTP_CLIENT_LOCK = threading.Lock()
_HTTP_CLIENT: httpx.Client | None = None


def clear_search_cache() -> None:
    """Clear the bounded in-memory search LRU cache."""
    with _CACHE_LOCK:
        _SEARCH_CACHE.clear()


def close_search_http_client() -> None:
    """Close and reset the pooled httpx.Client."""
    global _HTTP_CLIENT
    with _HTTP_CLIENT_LOCK:
        if _HTTP_CLIENT is not None and not _HTTP_CLIENT.is_closed:
            _HTTP_CLIENT.close()
        _HTTP_CLIENT = None


def _get_http_client() -> httpx.Client:
    """Return a thread-safe pooled httpx.Client."""
    global _HTTP_CLIENT
    if _HTTP_CLIENT is not None and not _HTTP_CLIENT.is_closed:
        return _HTTP_CLIENT
    with _HTTP_CLIENT_LOCK:
        if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
            _HTTP_CLIENT = httpx.Client(
                limits=httpx.Limits(
                    max_connections=20,
                    max_keepalive_connections=10,
                ),
                follow_redirects=False,
            )
        return _HTTP_CLIENT


def _load_runtime_settings() -> Any:
    """Load fresh settings (supporting env overrides, Secret Manager, and test stubs)."""
    try:
        return get_settings(load_env=True, use_cache=False)
    except TypeError:
        return get_settings()
    except ValueError:
        # Fallback for isolated unit tests that set partial env vars (e.g., APP_ENV=prod alone)
        raw_timeout = os.getenv("SEARCH_TIMEOUT_SECONDS", "5.0")
        try:
            timeout_val = float(raw_timeout)
        except ValueError:
            timeout_val = 5.0
        return SimpleNamespace(
            app_env=os.getenv("APP_ENV", "dev").strip().lower(),
            search_mode=os.getenv("SEARCH_MODE", "auto").strip().lower(),
            search_timeout_seconds=timeout_val,
            tavily_api_key_value=os.getenv("TAVILY_API_KEY", "").strip(),
            enable_input_sanitization=os.getenv("ENABLE_INPUT_SANITIZATION", "true").strip().lower()
            not in {"0", "false", "no", "off"},
        )


def _resolve_search_mode(search_mode: str | None = None, settings: Any | None = None) -> str:
    candidate = search_mode
    if candidate is None:
        candidate = getattr(settings, "search_mode", None) or os.getenv("SEARCH_MODE", "auto")
    mode = str(candidate).strip().lower()
    if mode in {"auto", "live", "mock"}:
        return mode
    return "auto"


def _is_retryable_http_error(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status == 429 or status >= 500
    return False


@retry(
    retry=retry_if_exception(_is_retryable_http_error),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.25, min=0.25, max=2.0),
    reraise=True,
)
def _post_tavily(payload: dict[str, Any], api_key: str, timeout: float) -> dict[str, Any]:
    client = _get_http_client()
    response = client.post(
        "https://api.tavily.com/search",
        json=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        timeout=timeout,
    )
    response.raise_for_status()
    return dict(response.json())


def _sanitize_scraped_url(url: str) -> str:
    cleaned = url.strip().replace("\r", "").replace("\n", "")
    parsed = urlparse(cleaned)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return cleaned
    return ""


def _search_via_tavily(
    company: str,
    api_key: str,
    timeout: float,
    *,
    sanitization_enabled: bool = True,
) -> tuple[list[str], list[str]]:
    current_year = datetime.now(UTC).year
    payload = {
        "query": f"{company} enterprise software news {current_year}",
        "topic": "news",
        "max_results": 3,
    }
    data = _post_tavily(payload, api_key=api_key, timeout=timeout)
    results = data.get("results", []) or []

    news: list[str] = []
    sources: list[str] = []
    for item in results[:3]:
        raw_title = (item.get("title") or "").strip()
        raw_snippet = (item.get("content") or "").strip()
        title = sanitize_untrusted_text(raw_title, enabled=sanitization_enabled)
        if not title and raw_snippet:
            title = sanitize_untrusted_text(raw_snippet[:200], enabled=sanitization_enabled)
        if title:
            news.append(title)

        safe_url = _sanitize_scraped_url(str(item.get("url") or ""))
        if safe_url:
            domain = sanitize_untrusted_text(
                urlparse(safe_url).netloc or safe_url,
                enabled=sanitization_enabled,
            )
            sources.append(f"{domain} ({safe_url})")
    return news, sources


def _search_via_ddgs(
    company: str,
    timeout: float,
    *,
    sanitization_enabled: bool = True,
) -> tuple[list[str], list[str]]:
    from ddgs import DDGS

    current_year = datetime.now(UTC).year
    news: list[str] = []
    sources: list[str] = []

    client = DDGS(timeout=int(max(1, timeout)))
    raw_items: list[dict[str, Any]] = []
    try:
        raw_items = list(client.news(f"{company} technology news", max_results=3))
    except Exception as exc:
        log_warning("ddgs.news failed for '%s': %s. Trying text search.", company, exc)

    if not raw_items:
        raw_items = list(
            client.text(
                f"{company} company news {current_year}",
                max_results=3,
                backend="auto",
            )
        )

    for item in raw_items[:3]:
        raw_title = (item.get("title") or "").strip()
        raw_body = (item.get("body") or "").strip()
        title = sanitize_untrusted_text(raw_title, enabled=sanitization_enabled)
        if not title and raw_body:
            title = sanitize_untrusted_text(raw_body[:200], enabled=sanitization_enabled)

        source_name = sanitize_untrusted_text(
            str(item.get("source") or ""), enabled=sanitization_enabled
        )
        safe_url = _sanitize_scraped_url(str(item.get("url") or item.get("href") or ""))

        if title:
            news.append(title)
        if source_name and safe_url:
            sources.append(f"{source_name} ({safe_url})")
        elif safe_url:
            domain = sanitize_untrusted_text(
                urlparse(safe_url).netloc or safe_url,
                enabled=sanitization_enabled,
            )
            sources.append(f"{domain} ({safe_url})")
        elif source_name:
            sources.append(source_name)

    return news, sources


def _cache_get(cache_key: tuple[str, str]) -> dict[str, Any] | None:
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _SEARCH_CACHE.get(cache_key)
        if cached is None:
            return None
        cached_at, payload = cached
        if (now - cached_at) >= _CACHE_TTL_SECONDS:
            del _SEARCH_CACHE[cache_key]
            return None
        _SEARCH_CACHE.move_to_end(cache_key)
        return copy.deepcopy(payload)


def _cache_set(cache_key: tuple[str, str], payload: dict[str, Any]) -> None:
    now = time.monotonic()
    with _CACHE_LOCK:
        _SEARCH_CACHE[cache_key] = (now, copy.deepcopy(payload))
        _SEARCH_CACHE.move_to_end(cache_key)
        while len(_SEARCH_CACHE) > _SEARCH_CACHE_MAX_SIZE:
            _SEARCH_CACHE.popitem(last=False)


def search_company_news_with_sources(
    company: str,
    search_mode: str | None = None,
    *,
    tavily_api_key: str | None = None,
) -> dict[str, Any]:
    """
    Search recent company news using live search (Tavily or DuckDuckGo ddgs).

    - Under SEARCH_MODE=live (or APP_ENV=prod): FAILS CLOSED by raising IntegrationError
      if live search fails or returns no results (never falls back to mock fixtures).
    - Under SEARCH_MODE=mock (non-prod only): uses exact-match mock fixtures.
    - Under SEARCH_MODE=auto (non-prod only): tries live search, then falls back to mock.
    """
    settings = _load_runtime_settings()
    app_env = str(getattr(settings, "app_env", os.getenv("APP_ENV", "dev"))).strip().lower()
    mode = _resolve_search_mode(search_mode, settings=settings)

    if app_env == "prod" and mode == "mock":
        raise IntegrationError("Mock search mode is forbidden in production (APP_ENV=prod).")

    normalized_company = str(company or "").strip()
    if not normalized_company:
        raise ValueError("company must not be empty.")

    cache_key = (normalized_company.lower(), mode)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    timeout = float(getattr(settings, "search_timeout_seconds", 5.0) or 5.0)
    sanitization_enabled = bool(getattr(settings, "enable_input_sanitization", True))
    resolved_tavily_key = (
        tavily_api_key
        if tavily_api_key is not None
        else (getattr(settings, "tavily_api_key_value", "") or os.getenv("TAVILY_API_KEY", ""))
    ).strip()

    live_errors: list[str] = []

    if mode != "mock":
        if resolved_tavily_key:
            try:
                news, sources = _search_via_tavily(
                    normalized_company,
                    resolved_tavily_key,
                    timeout,
                    sanitization_enabled=sanitization_enabled,
                )
                if news:
                    log_info(
                        "Live Tavily search succeeded for '%s' (%d items).",
                        normalized_company,
                        len(news),
                    )
                    payload = {
                        "company": normalized_company,
                        "recent_news": news[:3],
                        "sources": sources[:3] or ["Tavily Search"],
                        "search_mode": "tavily",
                    }
                    _cache_set(cache_key, payload)
                    return copy.deepcopy(payload)
                live_errors.append("tavily returned 0 results")
            except Exception as exc:
                live_errors.append(f"tavily: {type(exc).__name__}: {exc}")
                log_warning(
                    "Tavily search failed for '%s': %s. Falling back to ddgs.",
                    normalized_company,
                    exc,
                )

        try:
            news, sources = _search_via_ddgs(
                normalized_company,
                timeout,
                sanitization_enabled=sanitization_enabled,
            )
            if news:
                log_info(
                    "Live ddgs web search succeeded for '%s' (%d items).",
                    normalized_company,
                    len(news),
                )
                payload = {
                    "company": normalized_company,
                    "recent_news": news[:3],
                    "sources": sources[:3] or ["DuckDuckGo News"],
                    "search_mode": "ddgs",
                }
                _cache_set(cache_key, payload)
                return copy.deepcopy(payload)
            live_errors.append("ddgs returned 0 results")
        except Exception as exc:
            live_errors.append(f"ddgs: {type(exc).__name__}: {exc}")
            if mode == "live" or app_env == "prod":
                log_warning(
                    "Live web search failed for '%s' under strict mode: %s",
                    normalized_company,
                    exc,
                )
            else:
                log_warning(
                    "Live web search failed for '%s': %s. Falling back to mock DB.",
                    normalized_company,
                    exc,
                )

        if mode == "live" or app_env == "prod":
            detail = "; ".join(live_errors) or "no live results returned"
            raise IntegrationError(f"Live web search failed for '{normalized_company}': {detail}")

    mock_entry = lookup_mock_company(normalized_company, app_env=app_env)
    if mock_entry:
        payload = {
            "company": normalized_company,
            "recent_news": list(mock_entry["news"])[:3],
            "sources": list(mock_entry["sources"])[:3],
            "search_mode": "mock",
        }
        _cache_set(cache_key, payload)
        return copy.deepcopy(payload)

    current_year = datetime.now(UTC).year
    fallback_payload = {
        "company": normalized_company,
        "recent_news": [
            f"{normalized_company} announces major expansion of its cloud and enterprise workflow solutions.",
            f"{normalized_company} prioritizes automation of manual operations to improve efficiency in {current_year}.",
            f"{normalized_company} invests in security governance and compliance readiness across teams.",
        ],
        "sources": ["Simulated Industry Fallback"],
        "search_mode": "mock",
    }
    _cache_set(cache_key, fallback_payload)
    return copy.deepcopy(fallback_payload)


def search_company_news(
    company: str,
    search_mode: str | None = None,
    *,
    tavily_api_key: str | None = None,
) -> list[str]:
    """Search for the latest company news headlines (maximum 3)."""
    result = search_company_news_with_sources(
        company, search_mode=search_mode, tavily_api_key=tavily_api_key
    )
    return list(result["recent_news"])


def extract_pain_points(news: list[str], *, search_mode: str | None = None) -> list[str]:
    """
    Analyze news headlines and extract key business pain points.
    Only consults MOCK_COMPANY_DATABASE when running in mock mode outside prod.
    """
    app_env = os.getenv("APP_ENV", "dev").strip().lower()
    mode = (search_mode or "").strip().lower()

    if app_env != "prod" and mode in {"", "mock"}:
        for data in MOCK_COMPANY_DATABASE.values():
            if any(n in data["news"] for n in news):
                return list(data["pain_points"])[:3]

    pain_points: list[str] = []
    for item in news:
        item_lower = item.lower()
        if any(
            kw in item_lower for kw in ("expansion", "rapid", "scale", "growth", "global", "launch")
        ):
            pain_points.append(
                "Difficulty scaling operations and enterprise onboarding to match rapid growth."
            )
        if any(
            kw in item_lower
            for kw in ("workflow", "manual", "automation", "ai", "platform", "billing")
        ):
            pain_points.append(
                "Reliance on manual coordination across teams causing operational delays."
            )
        if any(
            kw in item_lower
            for kw in (
                "security",
                "compliance",
                "regulation",
                "governance",
                "audit",
                "cloud",
            )
        ):
            pain_points.append(
                "Pressure from strict security compliance, governance, and audit requirements."
            )

    deduped = list(dict.fromkeys(pain_points))
    if not deduped:
        deduped = [
            "Slow internal workflows lacking end-to-end automation for operational data.",
            "Limited real-time visibility for revenue and engineering decision-making.",
            "Customer and account support bottlenecks caused by growing enterprise demand.",
        ]
    return deduped[:3]


def _build_talking_points(
    *,
    company: str,
    recent_news: list[str],
    pain_points: list[str],
    search_mode: str | None = None,
) -> list[str]:
    """
    Generate SDR talking points grounded in `recent_news` and `pain_points`.
    NEVER overwrites live (`tavily`/`ddgs`/`cache`/`live`) results with mock fixtures.
    """
    effective_mode = (search_mode or "").strip().lower()
    app_env = os.getenv("APP_ENV", "dev").strip().lower()

    if effective_mode == "mock" and app_env != "prod":
        mock_entry = lookup_mock_company(company, app_env=app_env)
        if mock_entry and (not recent_news or any(n in mock_entry["news"] for n in recent_news)):
            return list(mock_entry["talking_points"])[:3]

    talking_points: list[str] = []
    if recent_news:
        talking_points.append(
            f"Saw the recent update on {company}: '{recent_news[0]}' — impressive momentum!"
        )
    else:
        talking_points.append(
            f"Following {company}'s recent enterprise expansion and technology roadmap."
        )

    if pain_points:
        talking_points.append(
            f"Teams tackling '{pain_points[0]}' use our AI workflow agents to eliminate manual bottlenecks."
        )

    talking_points.append(
        f"Would love to share benchmark metrics from similar teams scaling {company}-grade operations."
    )
    return talking_points[:3]


def generate_talking_points(
    research: CompanyResearch, *, search_mode: str | None = None
) -> list[str]:
    """
    Generate concise SDR conversation starters grounded in company news and pain points.
    Never overwrites live tavily/ddgs research with mock talking points.
    """
    resolved_mode = (
        search_mode if search_mode is not None else getattr(research, "search_mode", None)
    )
    return _build_talking_points(
        company=research.company,
        recent_news=list(research.recent_news),
        pain_points=list(research.pain_points),
        search_mode=resolved_mode,
    )


def research_company_profile(
    company: str,
    search_mode: str | None = None,
    *,
    tavily_api_key: str | None = None,
) -> dict[str, Any]:
    """
    Run full company intelligence step (live news + pain points + talking points + sources).
    Returns a JSON-serializable dictionary matching CompanyResearch.
    """
    news_payload = search_company_news_with_sources(
        company, search_mode=search_mode, tavily_api_key=tavily_api_key
    )
    news = news_payload["recent_news"]
    sources = news_payload["sources"]
    mode_used = news_payload["search_mode"]

    app_env = os.getenv("APP_ENV", "dev").strip().lower()
    if mode_used == "mock" and app_env != "prod":
        mock_entry = lookup_mock_company(company, app_env=app_env)
        if mock_entry:
            pain_points = list(mock_entry["pain_points"])[:3]
            talking_points = list(mock_entry["talking_points"])[:3]
        else:
            pain_points = extract_pain_points(news, search_mode=mode_used)
            talking_points = _build_talking_points(
                company=company,
                recent_news=news,
                pain_points=pain_points,
                search_mode=mode_used,
            )
    else:
        pain_points = extract_pain_points(news, search_mode=mode_used)
        talking_points = _build_talking_points(
            company=company,
            recent_news=news,
            pain_points=pain_points,
            search_mode=mode_used,
        )

    return {
        "company": news_payload["company"],
        "recent_news": news,
        "pain_points": pain_points,
        "talking_points": talking_points,
        "sources": sources,
        "search_mode": mode_used,
    }


__all__ = [
    "clear_search_cache",
    "close_search_http_client",
    "extract_pain_points",
    "generate_talking_points",
    "research_company_profile",
    "search_company_news",
    "search_company_news_with_sources",
]
