"""
Deterministic Schema Validation, Business Constraint Verification, and Latency/Cost Telemetry
for the DealPilot Multi-Agent Pipeline.
"""

from __future__ import annotations

import math
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from pydantic import BaseModel, ValidationError

from agents.crm_agent import CRMAgentOutputSchema
from agents.research_agent import ResearchAgentOutputSchema
from agents.scheduler_agent import SchedulerAgentOutputSchema
from agents.writer_agent import WriterAgentOutputSchema
from config import Settings


class SchemaCheckResult(BaseModel):
    agent_name: str
    valid: bool
    error: str = ""


class ConstraintCheckResult(BaseModel):
    name: str
    passed: bool
    details: str


def validate_pipeline_schemas(result: Dict[str, Any]) -> List[SchemaCheckResult]:
    """Validate each agent's output payload against its Pydantic schema."""
    mapping = [
        ("crm_agent", "ranked_leads", CRMAgentOutputSchema),
        ("research_agent", "company_research", ResearchAgentOutputSchema),
        ("writer_agent", "email_drafts", WriterAgentOutputSchema),
        ("scheduler_agent", "scheduler_result", SchedulerAgentOutputSchema),
    ]
    checks: List[SchemaCheckResult] = []
    for agent_name, key, schema_cls in mapping:
        payload = result.get(key)
        if payload is None:
            checks.append(
                SchemaCheckResult(
                    agent_name=agent_name,
                    valid=False,
                    error=f"Missing output key '{key}'",
                )
            )
            continue
        try:
            schema_cls.model_validate(payload)
            checks.append(SchemaCheckResult(agent_name=agent_name, valid=True))
        except ValidationError as exc:
            checks.append(
                SchemaCheckResult(
                    agent_name=agent_name, valid=False, error=str(exc)
                )
            )
    return checks


def evaluate_business_constraints(
    result: Dict[str, Any], expected_top_n: int
) -> List[ConstraintCheckResult]:
    """Check domain-specific business and formatting constraints across all 4 agents."""
    checks: List[ConstraintCheckResult] = []

    ranked_payload = result.get("ranked_leads") or {}
    ranked_list = ranked_payload.get("ranked_leads", []) if isinstance(ranked_payload, dict) else []

    # 1. CRM count, descending score order, YYYY-MM-DD dates
    scores = [float(item.get("score", 0.0)) for item in ranked_list]
    dates_ok = True
    for item in ranked_list:
        dt_str = str(item.get("lead", {}).get("last_contact_date", ""))
        try:
            datetime.strptime(dt_str, "%Y-%m-%d")
        except ValueError:
            dates_ok = False
            break
    sorted_ok = scores == sorted(scores, reverse=True)
    crm_ok = len(ranked_list) == expected_top_n and sorted_ok and dates_ok
    checks.append(
        ConstraintCheckResult(
            name="crm_top_n_sorted_dates",
            passed=crm_ok,
            details=f"count={len(ranked_list)}/{expected_top_n}, sorted_desc={sorted_ok}, dates_ok={dates_ok}",
        )
    )

    # 2. Research coverage and limits
    research_payload = result.get("company_research") or {}
    research_list = (
        research_payload.get("research_results", [])
        if isinstance(research_payload, dict)
        else []
    )
    crm_companies = {
        str(item.get("lead", {}).get("company", "")).strip().lower()
        for item in ranked_list
    }
    researched_companies = {
        str(item.get("company", "")).strip().lower() for item in research_list
    }
    coverage_ok = crm_companies.issubset(researched_companies) and bool(crm_companies)
    limits_ok = all(
        1 <= len(r.get("recent_news", [])) <= 3
        and len(r.get("pain_points", [])) >= 1
        and len(r.get("sources", [])) >= 1
        for r in research_list
    )
    checks.append(
        ConstraintCheckResult(
            name="research_coverage_and_limits",
            passed=coverage_ok and limits_ok,
            details=f"coverage={len(researched_companies)}/{len(crm_companies)}, limits_ok={limits_ok}",
        )
    )

    # 3. Writer subject <= 60 chars, body < 150 words, non-empty opening_hook, covers all leads
    drafts_payload = result.get("email_drafts") or {}
    drafts_list = (
        drafts_payload.get("drafts", []) if isinstance(drafts_payload, dict) else []
    )
    bad_subjects = [
        d.get("company")
        for d in drafts_list
        if not d.get("subject") or len(str(d.get("subject", ""))) > 60
    ]
    bad_bodies = [
        d.get("company")
        for d in drafts_list
        if not d.get("body") or len(str(d.get("body", "")).split()) >= 150
    ]
    hooks_ok = all(bool(str(d.get("opening_hook", "")).strip()) for d in drafts_list)
    writer_ok = (
        len(drafts_list) == len(ranked_list)
        and not bad_subjects
        and not bad_bodies
        and hooks_ok
    )
    checks.append(
        ConstraintCheckResult(
            name="writer_length_and_coverage",
            passed=writer_ok,
            details=f"drafts={len(drafts_list)}/{len(ranked_list)}, subject_violations={bad_subjects}, body_violations={bad_bodies}",
        )
    )

    # 4. Scheduler cadence (4 events per lead) + HTML briefing artifact exists
    sched_payload = result.get("scheduler_result") or {}
    events = (
        sched_payload.get("scheduled_events", [])
        if isinstance(sched_payload, dict)
        else []
    )
    html_path_str = str(sched_payload.get("briefing_html_path") or result.get("output_path") or "")
    html_exists = bool(html_path_str) and Path(html_path_str).exists() and Path(html_path_str).stat().st_size > 200
    expected_events = len(ranked_list) * 4
    sched_ok = (
        len(events) == expected_events
        and bool(sched_payload.get("briefing_sent"))
        and html_exists
    )
    checks.append(
        ConstraintCheckResult(
            name="scheduler_cadence_and_html",
            passed=sched_ok,
            details=f"events={len(events)}/{expected_events}, sent={sched_payload.get('briefing_sent')}, html_exists={html_exists}",
        )
    )

    return checks


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(pct * len(ordered)) - 1))
    return round(ordered[idx], 2)


def summarize_telemetry(
    runs: List[Dict[str, Any]], settings: Settings
) -> Dict[str, Any]:
    """Aggregate per-agent and end-to-end latency, token usage, cost, and MCP call counts."""
    agent_names = ("crm_agent", "research_agent", "writer_agent", "scheduler_agent")
    per_agent: Dict[str, Dict[str, Any]] = {}

    total_latencies: List[float] = []
    total_prompt = 0
    total_candidates = 0
    total_tokens = 0
    total_cost = 0.0
    total_mcp_calls = 0

    for r in runs:
        tel = r.get("telemetry") or {}
        total_latencies.append(float(tel.get("total_latency_ms", 0.0)))

    for name in agent_names:
        lats = []
        p_toks = 0
        c_toks = 0
        t_toks = 0
        cost = 0.0
        mcp_calls = 0
        for r in runs:
            a = ((r.get("telemetry") or {}).get("agents") or {}).get(name, {})
            lats.append(float(a.get("latency_ms", 0.0)))
            p_toks += int(a.get("prompt_tokens", 0))
            c_toks += int(a.get("candidates_tokens", 0))
            t_toks += int(a.get("total_tokens", 0))
            cost += float(
                a.get(
                    "estimated_cost_usd",
                    settings.estimate_cost_usd(settings.adk_model, p_toks, c_toks),
                )
            )
            mcp_calls += int(a.get("mcp_tool_calls", 0))

        n = max(1, len(runs))
        per_agent[name] = {
            "mean_latency_ms": round(sum(lats) / n, 2),
            "p95_latency_ms": _percentile(lats, 0.95),
            "avg_prompt_tokens": round(p_toks / n, 1),
            "avg_candidates_tokens": round(c_toks / n, 1),
            "avg_total_tokens": round(t_toks / n, 1),
            "avg_cost_usd": round(cost / n, 6),
            "avg_mcp_tool_calls": round(mcp_calls / n, 2),
        }
        total_prompt += p_toks
        total_candidates += c_toks
        total_tokens += t_toks
        total_cost += cost
        total_mcp_calls += mcp_calls

    n_runs = max(1, len(runs))
    avg_cost_per_briefing = round(total_cost / n_runs, 6)
    return {
        "runs": len(runs),
        "mean_total_latency_ms": round(sum(total_latencies) / n_runs, 2),
        "p95_total_latency_ms": _percentile(total_latencies, 0.95),
        "avg_total_tokens": round(total_tokens / n_runs, 1),
        "avg_prompt_tokens": round(total_prompt / n_runs, 1),
        "avg_candidates_tokens": round(total_candidates / n_runs, 1),
        "avg_cost_per_briefing_usd": avg_cost_per_briefing,
        "projected_cost_per_1000_briefings_usd": round(avg_cost_per_briefing * 1000.0, 2),
        "avg_mcp_tool_calls_per_run": round(total_mcp_calls / n_runs, 2),
        "agents": per_agent,
    }
