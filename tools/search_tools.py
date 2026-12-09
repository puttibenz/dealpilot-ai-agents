"""
Search Tools — Live Web Search (Tavily / DuckDuckGo ddgs) with structured mock fallback.
All logging writes strictly to stderr for MCP stdio safety.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Tuple
from urllib.parse import urlparse

import httpx

from models.data_models import CompanyResearch
from utils.logging import log_info, log_warning

_CACHE_LOCK = threading.Lock()
_SEARCH_CACHE: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
_CACHE_TTL_SECONDS = 900.0


# Deterministic mock fallback database aligned with realistic B2B companies in data/mock_crm.csv
MOCK_COMPANY_DATABASE: Dict[str, Dict[str, List[str]]] = {
    "stripe": {
        "news": [
            "Stripe expands global billing and stablecoin settlement capabilities for enterprise platforms",
            "Stripe introduces AI-powered revenue recognition and billing automation workflows",
            "Enterprise SaaS platforms adopt Stripe Billing at scale across international markets",
        ],
        "pain_points": [
            "High transaction volume across multi-currency markets creates reconciliation overhead.",
            "Enterprise revenue operations teams face manual review backlogs during rapid billing expansion.",
            "Strict compliance and financial audit requirements slow down custom enterprise reporting.",
        ],
        "talking_points": [
            "Congrats on Stripe's continued global billing infrastructure expansion!",
            "We help high-volume revenue ops teams cut manual reconciliation and reporting overhead.",
            "Our AI agents integrate alongside enterprise billing workflows to accelerate compliance audits.",
        ],
        "sources": ["Stripe Newsroom", "FinTech Futures", "Bloomberg"],
    },
    "snowflake": {
        "news": [
            "Snowflake accelerates enterprise AI data cloud deployments for Fortune 500 analytics teams",
            "Snowflake announces new governance and lineage automation features for multi-cloud workloads",
            "Enterprise customers scale real-time data pipelines on Snowflake's AI Data Cloud",
        ],
        "pain_points": [
            "Rapid AI workload adoption increases data governance and access-control complexity.",
            "Manual pipeline monitoring slows down enterprise data engineering response times.",
            "Cross-cloud compliance reporting requires significant coordination across teams.",
        ],
        "talking_points": [
            "Impressive momentum with Snowflake's enterprise AI Data Cloud adoption!",
            "We help data governance teams automate pipeline compliance checks and reduce manual audits.",
            "Our agents surface real-time operational bottlenecks before they impact SLA targets.",
        ],
        "sources": ["Snowflake Blog", "TechCrunch", "VentureBeat"],
    },
    "datadog": {
        "news": [
            "Datadog expands AI-assisted observability and automated incident triage across cloud stacks",
            "Datadog reports strong enterprise adoption of unified security and APM monitoring",
            "Cloud engineering teams scale distributed tracing on Datadog to handle microservice growth",
        ],
        "pain_points": [
            "Alert fatigue and high telemetry volume overwhelm on-call engineering workflows.",
            "Connecting security findings with application performance incidents takes manual effort.",
            "Scaling observability budgets efficiently across fast-growing cloud clusters is challenging.",
        ],
        "talking_points": [
            "Excited to see Datadog's latest AI-assisted observability capabilities!",
            "We help enterprise ops teams reduce alert triage latency and automate root-cause summaries.",
            "Our workflow agents complement observability stacks by automating cross-team follow-ups.",
        ],
        "sources": ["Datadog Press", "InfoQ", "The New Stack"],
    },
    "hashicorp": {
        "news": [
            "HashiCorp advances multi-cloud infrastructure automation and secrets governance for enterprises",
            "Platform engineering teams adopt HashiCorp Terraform and Vault for policy-as-code workflows",
            "HashiCorp highlights zero-trust infrastructure provisioning across hybrid cloud environments",
        ],
        "pain_points": [
            "Managing policy compliance across multi-cloud Terraform pipelines creates approval bottlenecks.",
            "Manual secrets rotation audits consume valuable platform engineering time.",
            "Coordinating infrastructure governance between security and DevOps teams slows deployments.",
        ],
        "talking_points": [
            "Great to see HashiCorp's continued focus on multi-cloud infrastructure governance!",
            "We help platform teams automate compliance readiness checks across infrastructure workflows.",
            "Our AI agents streamline cross-team approvals without sacrificing zero-trust guardrails.",
        ],
        "sources": ["HashiCorp Blog", "Cloud Native Now", "SiliconANGLE"],
    },
    "gitlab": {
        "news": [
            "GitLab expands DevSecOps AI workflow automation across enterprise software delivery pipelines",
            "Enterprise engineering organizations consolidate CI/CD and security scanning on GitLab",
            "GitLab enhances compliance reporting for regulated software engineering teams",
        ],
        "pain_points": [
            "Security compliance gates in CI/CD pipelines often create merge bottlenecks for developers.",
            "Engineering leaders lack unified visibility into release risk across distributed repositories.",
            "Manual vulnerability triage delays deployment cycles in regulated environments.",
        ],
        "talking_points": [
            "Congrats on GitLab's latest DevSecOps workflow automation milestones!",
            "We help engineering organizations accelerate vulnerability triage and compliance sign-offs.",
            "Our AI agents integrate directly into enterprise delivery cadences to remove review backlogs.",
        ],
        "sources": ["GitLab Blog", "SD Times", "DevOps.com"],
    },
    "cloudflare": {
        "news": [
            "Cloudflare strengthens global edge security and zero-trust network protection for enterprises",
            "Cloudflare expands developer platform capabilities for low-latency serverless AI workloads",
            "Global enterprises adopt Cloudflare SASE to consolidate perimeter security operations",
        ],
        "pain_points": [
            "Edge security teams face rising volumes of distributed threat telemetry to triage daily.",
            "Coordinating incident response across global edge deployments strains SOC bandwidth.",
            "Migrating legacy network policies to zero-trust architectures requires careful orchestration.",
        ],
        "talking_points": [
            "Impressive growth across Cloudflare's zero-trust and AI edge offerings!",
            "We help SOC and network ops teams automate repetitive incident summaries and escalations.",
            "Our multi-agent workflows reduce triage delays across distributed enterprise security teams.",
        ],
        "sources": ["Cloudflare Blog", "Dark Reading", "Reuters"],
    },
    "mongodb": {
        "news": [
            "MongoDB scales vector search and operational AI data capabilities for enterprise developers",
            "MongoDB highlights mission-critical workload migrations across global financial and SaaS firms",
            "Engineering teams leverage MongoDB Atlas to unify operational and AI application data",
        ],
        "pain_points": [
            "Scaling operational data clusters alongside new AI vector workloads increases tuning overhead.",
            "Enterprise teams need faster compliance audit reporting across distributed databases.",
            "Manual capacity planning and performance diagnostics slow product release velocity.",
        ],
        "talking_points": [
            "Great momentum with MongoDB Atlas AI and vector search adoption!",
            "We help data platform teams automate operational compliance reviews and capacity alerts.",
            "Our AI agents turn database telemetry into actionable executive and ops briefings.",
        ],
        "sources": ["MongoDB News", "TechTarget", "ZDNET"],
    },
}


def _resolve_search_mode(search_mode: str | None = None) -> str:
    mode = (search_mode or os.getenv("SEARCH_MODE", "auto")).strip().lower()
    if mode in {"auto", "live", "mock"}:
        return mode
    return "auto"


def _search_via_tavily(
    company: str, api_key: str, timeout: float
) -> Tuple[List[str], List[str]]:
    payload = {
        "api_key": api_key,
        "query": f"{company} enterprise software news 2026",
        "topic": "news",
        "max_results": 3,
    }
    response = httpx.post(
        "https://api.tavily.com/search", json=payload, timeout=timeout
    )
    response.raise_for_status()
    data = response.json()
    results = data.get("results", []) or []

    news: List[str] = []
    sources: List[str] = []
    for item in results[:3]:
        title = (item.get("title") or "").strip()
        url = (item.get("url") or "").strip()
        if title:
            news.append(title)
        if url:
            domain = urlparse(url).netloc or url
            sources.append(f"{domain} ({url})")
    return news, sources


def _search_via_ddgs(company: str, timeout: float) -> Tuple[List[str], List[str]]:
    from ddgs import DDGS

    news: List[str] = []
    sources: List[str] = []

    client = DDGS(timeout=int(max(1, timeout)))
    raw_items: List[Dict[str, Any]] = []
    try:
        raw_items = list(client.news(f"{company} technology news", max_results=3))
    except Exception as exc:
        log_warning(f"ddgs.news failed for {company}: {exc}. Trying text search.")

    if not raw_items:
        raw_items = list(
            client.text(
                f"{company} company news 2026", max_results=3, backend="auto"
            )
        )

    for item in raw_items[:3]:
        title = (item.get("title") or "").strip()
        source_name = (item.get("source") or "").strip()
        url = (item.get("url") or item.get("href") or "").strip()
        if title:
            news.append(title)
        if source_name and url:
            sources.append(f"{source_name} ({url})")
        elif url:
            domain = urlparse(url).netloc or url
            sources.append(f"{domain} ({url})")
        elif source_name:
            sources.append(source_name)

    return news, sources


def _lookup_mock_company(company: str) -> Dict[str, List[str]] | None:
    company_lower = company.lower().strip()
    for name, data in MOCK_COMPANY_DATABASE.items():
        if name in company_lower or company_lower in name:
            return data
    return None


def search_company_news_with_sources(
    company: str, search_mode: str | None = None
) -> Dict[str, Any]:
    """
    Search recent company news using live search (Tavily or DuckDuckGo ddgs)
    with deterministic fallback to MOCK_COMPANY_DATABASE when search_mode='mock'
    or live search is unavailable.
    """
    mode = _resolve_search_mode(search_mode)
    cache_key = (company.strip().lower(), mode)
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _SEARCH_CACHE.get(cache_key)
        if cached and (now - cached[0]) < _CACHE_TTL_SECONDS:
            return dict(cached[1])

    timeout = float(os.getenv("SEARCH_TIMEOUT_SECONDS", "5.0"))
    tavily_key = os.getenv("TAVILY_API_KEY", "").strip()

    if mode != "mock":
        if tavily_key:
            try:
                news, sources = _search_via_tavily(company, tavily_key, timeout)
                if news:
                    log_info(
                        f"Live Tavily search succeeded for '{company}' ({len(news)} items)."
                    )
                    payload = {
                        "company": company,
                        "recent_news": news[:3],
                        "sources": sources[:3] or ["Tavily Search"],
                        "search_mode": "tavily",
                    }
                    with _CACHE_LOCK:
                        _SEARCH_CACHE[cache_key] = (now, dict(payload))
                    return payload
            except Exception as exc:
                log_warning(
                    f"Tavily search failed for '{company}': {exc}. Falling back to ddgs."
                )

        try:
            news, sources = _search_via_ddgs(company, timeout)
            if news:
                log_info(
                    f"Live ddgs web search succeeded for '{company}' ({len(news)} items)."
                )
                payload = {
                    "company": company,
                    "recent_news": news[:3],
                    "sources": sources[:3] or ["DuckDuckGo News"],
                    "search_mode": "ddgs",
                }
                with _CACHE_LOCK:
                    _SEARCH_CACHE[cache_key] = (now, dict(payload))
                return payload
        except Exception as exc:
            if mode == "live":
                log_warning(
                    f"Live web search failed for '{company}' under live mode: {exc}"
                )
            else:
                log_warning(
                    f"Live web search failed for '{company}': {exc}. Falling back to mock DB."
                )

    mock_entry = _lookup_mock_company(company)
    if mock_entry:
        payload = {
            "company": company,
            "recent_news": list(mock_entry["news"])[:3],
            "sources": list(mock_entry["sources"])[:3],
            "search_mode": "mock",
        }
        with _CACHE_LOCK:
            _SEARCH_CACHE[cache_key] = (now, dict(payload))
        return payload

    return {
        "company": company,
        "recent_news": [
            f"{company} announces major expansion of its cloud and enterprise workflow solutions.",
            f"{company} prioritizes automation of manual operations to improve efficiency in 2026.",
            f"{company} invests in security governance and compliance readiness across teams.",
        ],
        "sources": ["Simulated Industry Fallback"],
        "search_mode": "mock",
    }


def search_company_news(
    company: str, search_mode: str | None = None
) -> List[str]:
    """
    Search for the latest company news headlines (maximum 3).
    """
    result = search_company_news_with_sources(company, search_mode=search_mode)
    return result["recent_news"]


def extract_pain_points(news: List[str]) -> List[str]:
    """
    Analyze news headlines and extract key business pain points.
    """
    for data in MOCK_COMPANY_DATABASE.values():
        if any(n in data["news"] for n in news):
            return list(data["pain_points"])[:3]

    pain_points: List[str] = []
    for item in news:
        item_lower = item.lower()
        if any(
            kw in item_lower
            for kw in ("expansion", "rapid", "scale", "growth", "global", "launch")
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
            for kw in ("security", "compliance", "regulation", "governance", "audit", "cloud")
        ):
            pain_points.append(
                "Pressure from strict security compliance, governance, and audit requirements."
            )

    # Deduplicate while preserving order
    deduped = list(dict.fromkeys(pain_points))
    if not deduped:
        deduped = [
            "Slow internal workflows lacking end-to-end automation for operational data.",
            "Limited real-time visibility for revenue and engineering decision-making.",
            "Customer and account support bottlenecks caused by growing enterprise demand.",
        ]
    return deduped[:3]


def generate_talking_points(research: CompanyResearch) -> List[str]:
    """
    Generate concise SDR conversation starters grounded in company news and pain points.
    """
    mock_entry = _lookup_mock_company(research.company)
    if mock_entry:
        return list(mock_entry["talking_points"])[:3]

    talking_points: List[str] = []
    if research.recent_news:
        talking_points.append(
            f"Saw the recent update on {research.company}: '{research.recent_news[0]}' — impressive momentum!"
        )
    else:
        talking_points.append(
            f"Following {research.company}'s recent enterprise expansion and technology roadmap."
        )

    if research.pain_points:
        talking_points.append(
            f"Teams tackling '{research.pain_points[0]}' use our AI workflow agents to eliminate manual bottlenecks."
        )

    talking_points.append(
        f"Would love to share benchmark metrics from similar teams scaling {research.company}-grade operations."
    )
    return talking_points[:3]


def research_company_profile(
    company: str, search_mode: str | None = None
) -> Dict[str, Any]:
    """
    Run full company intelligence step (live news + pain points + talking points + sources).
    Returns a JSON-serializable dictionary.
    """
    news_payload = search_company_news_with_sources(company, search_mode=search_mode)
    news = news_payload["recent_news"]
    sources = news_payload["sources"]
    mode_used = news_payload["search_mode"]

    mock_entry = _lookup_mock_company(company)
    if mode_used == "mock" and mock_entry:
        pain_points = list(mock_entry["pain_points"])[:3]
        talking_points = list(mock_entry["talking_points"])[:3]
    else:
        pain_points = extract_pain_points(news)
        research_obj = CompanyResearch(
            company=company,
            recent_news=news,
            pain_points=pain_points,
            talking_points=[],
            sources=sources,
        )
        talking_points = generate_talking_points(research_obj)

    return {
        "company": company,
        "recent_news": news,
        "pain_points": pain_points,
        "talking_points": talking_points,
        "sources": sources,
        "search_mode": mode_used,
    }
