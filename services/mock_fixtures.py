"""
Deterministic Mock Company Research Fixtures for Dev/Test Mode.
Strictly isolated from production runtime (raises IntegrationError when APP_ENV=prod)
and uses exact normalized matching to prevent false-positive substring matches.
"""

from __future__ import annotations

import os

from models.schemas import IntegrationError

# Deterministic mock database aligned with realistic B2B companies in data/mock_crm.csv
MOCK_COMPANY_DATABASE: dict[str, dict[str, list[str]]] = {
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


def lookup_mock_company(
    company_name: str, *, app_env: str | None = None
) -> dict[str, list[str]] | None:
    """
    Look up deterministic mock company research by exact normalized name (`.strip().lower()`).

    Raises IntegrationError if APP_ENV == "prod".
    Never performs substring matching, preventing false positives on queries like "", "data", or "cloud".
    """
    resolved_env = (app_env or os.getenv("APP_ENV", "dev")).strip().lower()
    if resolved_env == "prod":
        raise IntegrationError("Mock company fixtures cannot be used in production (APP_ENV=prod).")

    if not isinstance(company_name, str):
        return None
    normalized = company_name.strip().lower()
    if not normalized:
        return None

    entry = MOCK_COMPANY_DATABASE.get(normalized)
    if entry is None:
        return None

    return {key: list(values) for key, values in entry.items()}


__all__ = ["MOCK_COMPANY_DATABASE", "lookup_mock_company"]
