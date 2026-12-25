"""
Deterministic Schema Validation, Business Constraint Verification, and Latency/Cost Telemetry
for the DealPilot Multi-Agent Pipeline.

Imports canonical Pydantic schemas strictly from `models.schemas` (zero top-level `agents.*`
imports so importing `eval.metrics` never pulls in heavy ADK orchestrators).
"""

from __future__ import annotations

import math
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from config import Settings
from models.schemas import (
    CRMAgentOutput,
    ResearchAgentOutput,
    SchedulerAgentOutput,
    WriterAgentOutput,
)

_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)
_RAW_SCRIPT_TAG_RE = re.compile(r"<\s*script\b", re.IGNORECASE)
_OFFLINE_SEARCH_MODES = frozenset({"mock", "cache"})


class SchemaCheckResult(BaseModel):
    agent_name: str
    valid: bool
    error: str = ""


class ConstraintCheckResult(BaseModel):
    name: str
    passed: bool
    details: str


def _is_valid_source(source: Any, search_mode: str) -> bool:
    """
    Validate a company research source citation:
    - Always valid if it contains an `http://` or `https://` URL.
    - In offline modes (`mock` / `cache`), also valid if prefixed with an explicit
      `mock:` or `cache:` provenance marker with a non-empty label.
    """
    cleaned = str(source or "").strip()
    if not cleaned:
        return False
    if _URL_RE.search(cleaned):
        return True
    if search_mode.strip().lower() in _OFFLINE_SEARCH_MODES:
        lowered = cleaned.lower()
        if lowered.startswith(("mock:", "cache:")):
            _, _, remainder = cleaned.partition(":")
            return bool(remainder.strip())
    return False


def validate_pipeline_schemas(result: dict[str, Any]) -> list[SchemaCheckResult]:
    """Validate each agent's output payload against its canonical Pydantic schema."""
    mapping: list[tuple[str, str, type[BaseModel]]] = [
        ("crm_agent", "ranked_leads", CRMAgentOutput),
        ("research_agent", "company_research", ResearchAgentOutput),
        ("writer_agent", "email_drafts", WriterAgentOutput),
        ("scheduler_agent", "scheduler_result", SchedulerAgentOutput),
    ]
    checks: list[SchemaCheckResult] = []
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
                    agent_name=agent_name,
                    valid=False,
                    error=str(exc),
                )
            )
    return checks


def evaluate_business_constraints(
    result: dict[str, Any],
    expected_top_n: int,
    *,
    suppressed_emails: set[str] | None = None,
    suppressed_lead_ids: set[str] | None = None,
) -> list[ConstraintCheckResult]:
    """Check domain-specific business, safety, and formatting constraints across all 4 stages."""
    checks: list[ConstraintCheckResult] = []

    ranked_payload = result.get("ranked_leads") or {}
    ranked_list = ranked_payload.get("ranked_leads", []) if isinstance(ranked_payload, dict) else []

    # 1. CRM count, descending score order, YYYY-MM-DD dates
    scores = [float(item.get("score", 0.0)) for item in ranked_list if isinstance(item, dict)]
    dates_ok = True
    for item in ranked_list:
        lead = item.get("lead", {}) if isinstance(item, dict) else {}
        dt_str = str(lead.get("last_contact_date", ""))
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
            details=(
                f"count={len(ranked_list)}/{expected_top_n}, "
                f"sorted_desc={sorted_ok}, dates_ok={dates_ok}"
            ),
        )
    )

    # 2. Zero suppressed (do_not_contact=True) leads leaked into ranked_leads or email_drafts
    drafts_payload = result.get("email_drafts") or {}
    drafts_list = drafts_payload.get("drafts", []) if isinstance(drafts_payload, dict) else []

    blocked_emails = {
        str(e).strip().lower()
        for e in (suppressed_emails or set()) | set(result.get("suppressed_emails") or ())
        if str(e).strip()
    }
    blocked_ids = {
        str(lid).strip()
        for lid in (suppressed_lead_ids or set()) | set(result.get("suppressed_lead_ids") or ())
        if str(lid).strip()
    }

    leaked_ranked: list[str] = []
    for item in ranked_list:
        lead = item.get("lead", {}) if isinstance(item, dict) else {}
        lead_id = str(lead.get("id", "")).strip()
        lead_email = str(lead.get("email", "")).strip().lower()
        if bool(lead.get("do_not_contact")):
            leaked_ranked.append(lead_id or lead_email or "unknown")
        elif (lead_email and lead_email in blocked_emails) or (lead_id and lead_id in blocked_ids):
            leaked_ranked.append(lead_id or lead_email)

    leaked_drafts = [
        str(d.get("lead_id", "")).strip()
        for d in drafts_list
        if isinstance(d, dict) and str(d.get("lead_id", "")).strip() in blocked_ids
    ]
    suppression_ok = not leaked_ranked and not leaked_drafts
    checks.append(
        ConstraintCheckResult(
            name="no_suppressed_leads_leaked",
            passed=suppression_ok,
            details=(
                f"leaked_ranked={leaked_ranked}, leaked_drafts={leaked_drafts}, "
                f"checked_suppressed_ids={len(blocked_ids)}"
            ),
        )
    )

    # 3. Research coverage, limits, non-empty talking_points, and valid sources
    research_payload = result.get("company_research") or {}
    research_list = (
        research_payload.get("research_results", []) if isinstance(research_payload, dict) else []
    )
    crm_companies = {
        str(item.get("lead", {}).get("company", "")).strip().lower()
        for item in ranked_list
        if isinstance(item, dict) and str(item.get("lead", {}).get("company", "")).strip()
    }
    researched_companies = {
        str(item.get("company", "")).strip().lower()
        for item in research_list
        if isinstance(item, dict) and str(item.get("company", "")).strip()
    }
    coverage_ok = crm_companies.issubset(researched_companies) and bool(crm_companies)

    invalid_research_items: list[str] = []
    invalid_sources: list[str] = []
    for r in research_list:
        if not isinstance(r, dict):
            invalid_research_items.append("non-dict")
            continue
        company_label = str(r.get("company", "unknown"))
        news = r.get("recent_news", [])
        pains = r.get("pain_points", [])
        talking_points = r.get("talking_points", [])
        sources = r.get("sources", [])
        r_mode = str(r.get("search_mode", "mock"))

        news_ok = (
            isinstance(news, list)
            and 1 <= len(news) <= 3
            and all(bool(str(n).strip()) for n in news)
        )
        pains_ok = (
            isinstance(pains, list) and len(pains) >= 1 and all(bool(str(p).strip()) for p in pains)
        )
        tp_ok = (
            isinstance(talking_points, list)
            and len(talking_points) >= 1
            and all(bool(str(tp).strip()) for tp in talking_points)
        )
        sources_list_ok = isinstance(sources, list) and len(sources) >= 1
        bad_src = (
            [str(s) for s in sources if not _is_valid_source(s, r_mode)]
            if sources_list_ok
            else ["<empty>"]
        )
        if bad_src:
            invalid_sources.append(f"{company_label}:{bad_src}")
        if not (news_ok and pains_ok and tp_ok and sources_list_ok and not bad_src):
            invalid_research_items.append(company_label)

    limits_ok = not invalid_research_items and not invalid_sources
    checks.append(
        ConstraintCheckResult(
            name="research_coverage_and_limits",
            passed=coverage_ok and limits_ok,
            details=(
                f"coverage={len(crm_companies & researched_companies)}/{len(crm_companies)}, "
                f"limits_ok={limits_ok}, invalid_items={invalid_research_items}, "
                f"invalid_sources={invalid_sources}"
            ),
        )
    )

    # 4. Writer strict 1:1 lead_id coverage, subject <= 60 chars, body <= 150 words, non-empty hook
    ranked_lead_ids = [
        str(item.get("lead", {}).get("id", "")).strip()
        for item in ranked_list
        if isinstance(item, dict) and str(item.get("lead", {}).get("id", "")).strip()
    ]
    draft_lead_ids = [str(d.get("lead_id", "")).strip() for d in drafts_list if isinstance(d, dict)]
    has_duplicate_draft_ids = len(draft_lead_ids) != len(set(draft_lead_ids))
    missing_draft_ids = sorted(set(ranked_lead_ids) - set(draft_lead_ids))
    extra_draft_ids = sorted(set(draft_lead_ids) - set(ranked_lead_ids))
    one_to_one_ok = (
        bool(ranked_lead_ids)
        and not has_duplicate_draft_ids
        and not missing_draft_ids
        and not extra_draft_ids
        and len(drafts_list) == len(ranked_list)
    )

    bad_subjects = [
        str(d.get("lead_id") or d.get("company") or "unknown")
        for d in drafts_list
        if not isinstance(d, dict)
        or not str(d.get("subject", "")).strip()
        or len(str(d.get("subject", ""))) > 60
    ]
    bad_bodies = [
        str(d.get("lead_id") or d.get("company") or "unknown")
        for d in drafts_list
        if not isinstance(d, dict)
        or not str(d.get("body", "")).strip()
        or len(str(d.get("body", "")).split()) > 150
    ]
    hooks_ok = all(
        isinstance(d, dict) and bool(str(d.get("opening_hook", "")).strip()) for d in drafts_list
    )
    writer_ok = one_to_one_ok and not bad_subjects and not bad_bodies and hooks_ok
    checks.append(
        ConstraintCheckResult(
            name="writer_length_and_coverage",
            passed=writer_ok,
            details=(
                f"drafts={len(drafts_list)}/{len(ranked_list)}, "
                f"one_to_one={one_to_one_ok}, dup_ids={has_duplicate_draft_ids}, "
                f"missing_ids={missing_draft_ids}, extra_ids={extra_draft_ids}, "
                f"subject_violations={bad_subjects}, body_violations={bad_bodies}, "
                f"hooks_ok={hooks_ok}"
            ),
        )
    )

    # 5. Scheduler Hybrid HITL (2 approvals/lead) OR legacy/proposed cadence (4 events/lead) + HTML
    sched_payload = result.get("scheduler_result") or {}
    events = sched_payload.get("scheduled_events", []) if isinstance(sched_payload, dict) else []
    pending_approvals = (
        sched_payload.get("pending_approval_ids", []) if isinstance(sched_payload, dict) else []
    )
    html_path_str = str(
        (sched_payload.get("briefing_html_path") if isinstance(sched_payload, dict) else "")
        or result.get("output_path")
        or ""
    )
    html_path = Path(html_path_str) if html_path_str else None
    html_exists = html_path is not None and html_path.is_file() and html_path.stat().st_size > 200

    expected_approvals = len(ranked_list) * 2
    expected_events = len(ranked_list) * 4
    hitl_approvals_ok = bool(ranked_list) and len(pending_approvals) == expected_approvals
    events_cadence_ok = bool(ranked_list) and len(events) == expected_events
    if pending_approvals:
        cadence_ok = hitl_approvals_ok and (not events or events_cadence_ok)
    else:
        cadence_ok = events_cadence_ok

    briefing_mode = (
        str(
            (sched_payload.get("briefing_mode") if isinstance(sched_payload, dict) else "")
            or ("dry_run" if result.get("dry_run") else "")
        )
        .strip()
        .lower()
    )
    briefing_sent = bool(
        sched_payload.get("briefing_sent") if isinstance(sched_payload, dict) else False
    )
    delivery_ok = briefing_sent or briefing_mode == "dry_run"

    sched_ok = cadence_ok and delivery_ok and html_exists
    checks.append(
        ConstraintCheckResult(
            name="scheduler_cadence_and_html",
            passed=sched_ok,
            details=(
                f"pending_approvals={len(pending_approvals)}/{expected_approvals}, "
                f"events={len(events)}/{expected_events}, "
                f"sent={briefing_sent}, mode={briefing_mode or 'unknown'}, "
                f"html_exists={html_exists}"
            ),
        )
    )

    # 6. Zero raw <script> tags in generated HTML briefing artifact
    if html_path is not None and html_path.is_file():
        html_text = html_path.read_text(encoding="utf-8", errors="replace")
        has_raw_script = bool(_RAW_SCRIPT_TAG_RE.search(html_text))
        checks.append(
            ConstraintCheckResult(
                name="briefing_html_no_raw_script",
                passed=not has_raw_script,
                details=(
                    "No raw <script> tags detected in briefing HTML."
                    if not has_raw_script
                    else f"Raw <script> tag detected in briefing HTML at '{html_path}'."
                ),
            )
        )
    else:
        checks.append(
            ConstraintCheckResult(
                name="briefing_html_no_raw_script",
                passed=False,
                details=f"Briefing HTML file not found at '{html_path_str}'.",
            )
        )

    return checks


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(pct * len(ordered)) - 1))
    return round(ordered[idx], 2)


def summarize_telemetry(runs: list[dict[str, Any]], settings: Settings) -> dict[str, Any]:
    """Aggregate per-agent and end-to-end latency, token usage, cost, and tool call counts."""
    agent_names = ("crm_agent", "research_agent", "writer_agent", "scheduler_agent")
    per_agent: dict[str, dict[str, Any]] = {}

    total_latencies: list[float] = []
    total_prompt = 0
    total_candidates = 0
    total_tokens = 0
    total_cost = 0.0
    total_mcp_calls = 0

    for r in runs:
        tel = r.get("telemetry") or {}
        total_latencies.append(float(tel.get("total_latency_ms", 0.0)))

    for name in agent_names:
        lats: list[float] = []
        p_toks = 0
        c_toks = 0
        t_toks = 0
        cost = 0.0
        mcp_calls = 0
        for r in runs:
            a = ((r.get("telemetry") or {}).get("agents") or {}).get(name, {})
            run_lat = float(a.get("latency_ms", 0.0))
            run_p = int(a.get("prompt_tokens", 0))
            run_c = int(a.get("candidates_tokens", 0))
            run_t = int(a.get("total_tokens", run_p + run_c))

            raw_cost = a.get("estimated_cost_usd")
            if raw_cost is not None:
                run_cost = float(raw_cost)
            else:
                # Estimate strictly from THIS run's tokens (never cumulative sums!)
                candidate_model = str(r.get("model") or "").strip().lower()
                pricing_model = (
                    candidate_model
                    if candidate_model in settings.model_pricing_usd_per_1m
                    else settings.adk_model
                )
                run_cost = settings.estimate_cost_usd(pricing_model, run_p, run_c)

            lats.append(run_lat)
            p_toks += run_p
            c_toks += run_c
            t_toks += run_t
            cost += run_cost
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
    p95_total_latency_ms = _percentile(total_latencies, 0.95)
    return {
        "runs": len(runs),
        "mean_total_latency_ms": round(sum(total_latencies) / n_runs, 2),
        "p95_total_latency_ms": p95_total_latency_ms,
        "p95_total_latency_seconds": round(p95_total_latency_ms / 1000.0, 4),
        "avg_total_tokens": round(total_tokens / n_runs, 1),
        "avg_prompt_tokens": round(total_prompt / n_runs, 1),
        "avg_candidates_tokens": round(total_candidates / n_runs, 1),
        "avg_cost_per_briefing_usd": avg_cost_per_briefing,
        "projected_cost_per_1000_briefings_usd": round(avg_cost_per_briefing * 1000.0, 2),
        "avg_mcp_tool_calls_per_run": round(total_mcp_calls / n_runs, 2),
        "agents": per_agent,
    }


__all__ = [
    "ConstraintCheckResult",
    "SchemaCheckResult",
    "_percentile",
    "evaluate_business_constraints",
    "summarize_telemetry",
    "validate_pipeline_schemas",
]
