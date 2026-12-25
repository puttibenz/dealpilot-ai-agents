"""
DealPilot Agent Evaluation Runner

Evaluates the real 4-stage Hybrid Deterministic ADK SequentialAgent pipeline across:
  1. Schema Validity & Business/Safety Constraints (including suppression & XSS checks)
  2. Style-Matching (async LLM-as-a-Judge in live mode / calibrated deterministic rubric in replay)
  3. Persona-Agnostic Cross-Persona Differentiation across all runs
  4. Per-Agent Latency, Token Usage, USD Cost, and Hard CI Regression Gates

Modes:
  - `replay` (default offline CI mode): Runs real `main.run_live_adk_pipeline` exercising
    DeterministicCRMStage + prompts/loader + Research/Writer instruction builders +
    research_company_profile + writer_guardrail_callback + DeterministicBriefingStage + Jinja2 HTML.
  - `live`: Runs real Gemini ADK pipeline + async Gemini LLM-as-a-Judge.
  - `demo`: Explicitly invokes `scripts.demo_pipeline.run_mcp_demo_pipeline`.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import re
import sys
import time
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from google.adk.agents import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.events import Event, EventActions
from google.genai import types
from pydantic import PrivateAttr

from agents.callbacks import safe_state_dict, writer_guardrail_callback
from agents.research_agent import (
    _build_research_instruction,
    _extract_ranked_companies,
)
from agents.writer_agent import _build_writer_instruction, load_sdr_style
from config import PROJECT_ROOT, get_settings
from eval.judge import (
    StyleJudgeResult,
    calibrate_deterministic_judge,
    create_judge_client,
    evaluate_persona_differentiation,
    evaluate_style_deterministic,
    evaluate_style_live,
)
from eval.metrics import (
    evaluate_business_constraints,
    summarize_telemetry,
    validate_pipeline_schemas,
)
from main import run_live_adk_pipeline
from models.schemas import (
    CompanyResearch,
    LeadEmailDraft,
    ResearchAgentOutput,
    SDRProfile,
    WriterAgentOutput,
)
from prompts.loader import load_prompt
from tools.search_tools import research_company_profile
from utils.logging import log_warning

DEFAULT_HOLDOUT_DATASET = PROJECT_ROOT / "eval" / "datasets" / "holdout_leads.csv"
_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)
_TRUTHY_STRINGS = frozenset({"1", "true", "yes", "y", "on"})


def _normalize_offline_sources(sources: list[str], search_mode: str) -> list[str]:
    """Ensure offline mock/cache sources carry explicit `mock:`/`cache:` provenance markers."""
    mode = search_mode.strip().lower()
    normalized: list[str] = []
    for src in sources:
        cleaned = str(src or "").strip()
        if not cleaned:
            continue
        if _URL_RE.search(cleaned) or cleaned.lower().startswith(("mock:", "cache:")):
            normalized.append(cleaned)
        elif mode in {"mock", "cache"}:
            normalized.append(f"{mode}:{cleaned}")
        else:
            normalized.append(cleaned)
    return normalized or [f"{mode or 'mock'}:Verified Offline Research"]


def _is_casual_profile(sdr_profile: dict[str, Any]) -> bool:
    desc = str(sdr_profile.get("style_description", "")).lower()
    if any(kw in desc for kw in ("casual", "conversational", "very brief", "modern")):
        return True
    if any(kw in desc for kw in ("professional", "formal", "very polite", "structured")):
        return False
    return str(sdr_profile.get("sdr_id", "")).strip().lower() == "sdr_002"


def _extract_first_name(raw_name: str) -> str:
    cleaned = re.sub(r"<[^>]*>", " ", str(raw_name or "")).strip()
    tokens = [tok for tok in cleaned.split() if tok]
    return tokens[0] if tokens else "there"


def _build_replay_draft(
    lead: dict[str, Any],
    research: dict[str, Any],
    sdr_profile: dict[str, Any],
) -> LeadEmailDraft:
    """
    Synthesize a deterministic persona-faithful draft strictly grounded in verified
    company research and the SDR profile's `approved_value_props` (never leaking CRM notes).
    """
    sdr_id = str(sdr_profile.get("sdr_id", "sdr_001"))
    sdr_name = str(sdr_profile.get("sdr_name", "SDR"))
    is_casual = _is_casual_profile(sdr_profile)

    lead_id = str(lead.get("id", "")).strip()
    lead_name = str(lead.get("name", "")).strip() or "Prospect"
    first_name = _extract_first_name(lead_name)
    company = str(lead.get("company", "your team")).strip() or "your team"

    news_list = [str(n).strip() for n in (research.get("recent_news") or []) if str(n).strip()]
    pain_list = [str(p).strip() for p in (research.get("pain_points") or []) if str(p).strip()]
    approved_props = [
        str(p).strip() for p in (sdr_profile.get("approved_value_props") or []) if str(p).strip()
    ]

    lead_news = news_list[0] if news_list else f"{company}'s enterprise platform initiatives"
    primary_pain = (
        pain_list[0].rstrip(".") if pain_list else "manual account research and briefing overhead"
    )
    has_30_pct = any("30%" in prop for prop in approved_props)

    if is_casual:
        subject = f"Quick note on {company}'s latest news"[:60]
        opening_hook = f"Saw the latest update on {company}—awesome momentum!"
        value_sentence = (
            "We built AI-assisted daily briefings that cut manual research overhead by up to 30% "
            "without adding headcount, with human review before anything goes out."
            if has_30_pct
            else "We built AI-assisted daily briefings with human review before anything goes out "
            "so lean revenue teams stay focused on live conversations."
        )
        body = (
            f"Hi {first_name},\n\n"
            f"{opening_hook} Specifically: {lead_news[:85]}.\n\n"
            f"When scaling fast, lean revenue teams often hit {primary_pain.lower()}. "
            f"{value_sentence}\n\n"
            f"Got 10 minutes for a quick chat this week? Let me know what day works best!\n\n"
            f"Talk soon,\n{sdr_name}"
        )
        notes = (
            f"Replay casual persona ({sdr_id}): Hi greeting, news-led hook on {company}, "
            f"grounded in research and approved value props, low-friction 10-min chat CTA."
        )
    else:
        subject = f"Operational Efficiency Overview for {company}"[:60]
        opening_hook = (
            f"Following {company}'s recent update ({lead_news[:62]}), "
            f"I wanted to share a concise operational overview."
        )
        value_sentence = (
            "In internal benchmarks, our structured multi-agent prioritization platform reduces "
            "manual daily SDR briefing preparation overhead by up to 30% while maintaining "
            "audit-ready governance and human-in-the-loop approval gates."
            if has_30_pct
            else "Our structured multi-agent workflow improves enterprise response SLA consistency "
            "with audit-ready governance and human-in-the-loop approval gates."
        )
        body = (
            f"Dear {first_name},\n\n"
            f"{opening_hook}\n\n"
            f"Enterprise teams growing at {company}'s pace commonly encounter "
            f"{primary_pain.lower()}. {value_sentence}\n\n"
            f"I would appreciate a brief 15-minute call this Thursday at 10:00 AM to review "
            f"how this framework applies to your team. Would you be available?\n\n"
            f"Best regards,\n{sdr_name}\nBusiness Development Department"
        )
        notes = (
            f"Replay formal persona ({sdr_id}): Dear greeting, structured value framing, "
            f"research-grounded hook on {company}, 15-min call CTA."
        )

    return LeadEmailDraft(
        lead_id=lead_id,
        lead_name=lead_name,
        company=company,
        subject=subject,
        body=body,
        opening_hook=opening_hook,
        personalization_notes=notes,
    )


class ReplayResearchAgent(BaseAgent):
    """
    Deterministic replay Research Agent executed inside the real ADK SequentialAgent.
    Exercises `prompts/loader.py`, `agents.research_agent._build_research_instruction`,
    and `tools.search_tools.research_company_profile`, validating `ResearchAgentOutput`.
    """

    name: str = "research_agent"
    description: str = (
        "Deterministic replay Research Agent invoking real prompt builders and search tools."
    )
    _last_latency_ms: float = PrivateAttr(default=0.0)
    _last_tool_calls: int = PrivateAttr(default=0)
    _last_tool_names: list[str] = PrivateAttr(default_factory=list)
    _last_prompt_hashes: dict[str, str] = PrivateAttr(default_factory=dict)

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        started = time.perf_counter()
        prompt = load_prompt("research_agent_prompt")
        self._last_prompt_hashes = {prompt.name: prompt.sha256}

        # Exercise the real production instruction builder (validates state & XML wrapping)
        instruction = _build_research_instruction(ReadonlyContext(ctx))
        if "<untrusted_data" not in instruction:
            raise RuntimeError(
                "ReplayResearchAgent expected XML <untrusted_data> boundary in research instruction."
            )

        state = ctx.session.state if ctx.session is not None else {}
        companies = _extract_ranked_companies(state)
        raw_mode = state.get("search_mode") if hasattr(state, "get") else None
        search_mode = str(raw_mode or "mock").strip().lower()

        research_items: list[CompanyResearch] = []
        tool_names: list[str] = []
        for company in companies:
            profile = await asyncio.to_thread(
                research_company_profile,
                company,
                search_mode,
            )
            tool_names.append("research_company")
            profile["sources"] = _normalize_offline_sources(
                list(profile.get("sources") or []),
                str(profile.get("search_mode") or search_mode),
            )
            research_items.append(CompanyResearch.model_validate(profile))

        output = ResearchAgentOutput(research_results=research_items)
        payload = output.model_dump(mode="json")

        self._last_latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        self._last_tool_calls = len(tool_names)
        self._last_tool_names = tool_names

        yield Event(
            invocation_id=ctx.invocation_id,
            author=self.name,
            actions=EventActions(state_delta={"company_research": payload}),
            content=types.Content(
                role="model",
                parts=[types.Part(text=json.dumps(payload, ensure_ascii=False))],
            ),
        )


class ReplayWriterAgent(BaseAgent):
    """
    Deterministic replay Writer Agent executed inside the real ADK SequentialAgent.
    Exercises `prompts/loader.py`, `agents.writer_agent._build_writer_instruction`,
    `WriterAgentOutput` validation, and the real `writer_guardrail_callback`.
    """

    name: str = "writer_agent"
    description: str = (
        "Deterministic replay Writer Agent invoking real prompt builders and writer guardrails."
    )
    _last_latency_ms: float = PrivateAttr(default=0.0)
    _last_prompt_hashes: dict[str, str] = PrivateAttr(default_factory=dict)

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        started = time.perf_counter()
        prompt = load_prompt("writer_agent_prompt")
        self._last_prompt_hashes = {prompt.name: prompt.sha256}

        # Exercise real production instruction builder (validates PII stripping + XML wrapping)
        instruction = _build_writer_instruction(ReadonlyContext(ctx))
        if "<untrusted_data" not in instruction:
            raise RuntimeError(
                "ReplayWriterAgent expected XML <untrusted_data> boundary in writer instruction."
            )

        state = ctx.session.state if ctx.session is not None else {}
        ranked_leads = safe_state_dict(state, "ranked_leads") or {}
        company_research = safe_state_dict(state, "company_research") or {}
        sdr_profile_raw = safe_state_dict(state, "sdr_profile")
        if isinstance(sdr_profile_raw, dict):
            sdr_profile = SDRProfile.model_validate(sdr_profile_raw).model_dump(mode="json")
        else:
            sdr_id = str(state.get("sdr_id") or get_settings().default_sdr_id)
            sdr_profile = load_sdr_style(sdr_id)

        research_by_company = {
            str(r.get("company", "")).strip().lower(): r
            for r in (company_research.get("research_results") or [])
            if isinstance(r, dict)
        }

        drafts: list[LeadEmailDraft] = []
        for item in ranked_leads.get("ranked_leads") or []:
            lead = item.get("lead", {}) if isinstance(item, dict) else {}
            comp_key = str(lead.get("company", "")).strip().lower()
            drafts.append(
                _build_replay_draft(
                    lead=lead,
                    research=research_by_company.get(comp_key, {}),
                    sdr_profile=sdr_profile,
                )
            )

        output = WriterAgentOutput(drafts=drafts)
        payload = output.model_dump(mode="json")
        self._last_latency_ms = round((time.perf_counter() - started) * 1000.0, 2)

        yield Event(
            invocation_id=ctx.invocation_id,
            author=self.name,
            actions=EventActions(state_delta={"email_drafts": payload}),
            content=types.Content(
                role="model",
                parts=[types.Part(text=json.dumps(payload, ensure_ascii=False))],
            ),
        )


def _load_suppressed_from_csv(dataset_path: Path) -> tuple[set[str], set[str]]:
    """Read any `do_not_contact=true` rows from a CSV dataset to verify suppression filtering."""
    suppressed_emails: set[str] = set()
    suppressed_ids: set[str] = set()
    if not dataset_path.is_file():
        return suppressed_emails, suppressed_ids
    with open(dataset_path, encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            raw_flag = str(row.get("do_not_contact", "")).strip().lower()
            if raw_flag in _TRUTHY_STRINGS:
                email = str(row.get("email", "")).strip().lower()
                lead_id = str(row.get("id", "")).strip()
                if email:
                    suppressed_emails.add(email)
                if lead_id:
                    suppressed_ids.add(lead_id)
    return suppressed_emails, suppressed_ids


def _merge_replay_telemetry(
    res: dict[str, Any],
    research_agent: ReplayResearchAgent,
    writer_agent: ReplayWriterAgent,
) -> None:
    """Attach replay agent wall-clock latency, tool calls, and prompt hashes into telemetry."""
    telemetry = res.setdefault("telemetry", {})
    agents_map = telemetry.setdefault("agents", {})

    r_slot = agents_map.setdefault(
        "research_agent",
        {
            "agent_name": "research_agent",
            "latency_ms": 0.0,
            "prompt_tokens": 0,
            "candidates_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "llm_calls": 0,
            "mcp_tool_calls": 0,
            "mcp_tool_names": [],
        },
    )
    if float(r_slot.get("latency_ms", 0.0)) == 0.0:
        r_slot["latency_ms"] = research_agent._last_latency_ms
    if int(r_slot.get("mcp_tool_calls", 0)) == 0:
        r_slot["mcp_tool_calls"] = research_agent._last_tool_calls
        r_slot["mcp_tool_names"] = list(research_agent._last_tool_names)

    w_slot = agents_map.setdefault(
        "writer_agent",
        {
            "agent_name": "writer_agent",
            "latency_ms": 0.0,
            "prompt_tokens": 0,
            "candidates_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "llm_calls": 0,
            "mcp_tool_calls": 0,
            "mcp_tool_names": [],
        },
    )
    if float(w_slot.get("latency_ms", 0.0)) == 0.0:
        w_slot["latency_ms"] = writer_agent._last_latency_ms

    hashes = res.setdefault("prompt_hashes", {})
    hashes.update(research_agent._last_prompt_hashes)
    hashes.update(writer_agent._last_prompt_hashes)
    tel_hashes = telemetry.setdefault("prompt_hashes", {})
    tel_hashes.update(hashes)


def _render_markdown_summary(report: dict[str, Any]) -> str:
    meta = report["metadata"]
    summary = report["summary"]
    tel = report["telemetry"]
    diff = report["persona_differentiation"]
    gates = report["gates"]

    lines = [
        "# DealPilot Agent Evaluation Report",
        "",
        f"- **Timestamp:** `{meta['timestamp']}`",
        f"- **Eval Mode:** `{meta['eval_mode']}` | **Search Mode:** `{meta['search_mode']}` | **Model:** `{meta['model']}`",
        f"- **Dataset:** `{meta['dataset']}` | **Judge:** `{meta['judge_model']}`",
        f"- **Overall Verdict:** **{'PASS' if report['passed'] else 'FAIL'}**",
        "",
        "## 1. CI Regression Gates Summary",
        "",
        "| Gate | Value | Threshold | Status |",
        "|---|---:|---:|:---:|",
        f"| Schema Validity Rate | {summary['schema_validity_rate'] * 100:.1f}% | 100.0% | {'PASS' if gates['schema_validity_rate']['passed'] else 'FAIL'} |",
        f"| Business Constraint Pass Rate | {summary['constraint_pass_rate'] * 100:.1f}% | 100.0% | {'PASS' if gates['constraint_pass_rate']['passed'] else 'FAIL'} |",
        f"| Min Draft Style Score (Floor) | {summary['min_draft_style_score']:.2f} / 5.0 | >= 3.00 | {'PASS' if gates['min_draft_style_score']['passed'] else 'FAIL'} |",
        f"| Mean Style-Match Score (1–5) | {summary['mean_style_score']:.2f} / 5.0 | >= 4.00 | {'PASS' if gates['mean_style_score']['passed'] else 'FAIL'} |",
        f"| P95 End-to-End Latency | {summary['p95_latency_seconds']:.2f}s | <= {meta['max_p95_latency_seconds']:.1f}s | {'PASS' if gates['p95_latency_seconds']['passed'] else 'FAIL'} |",
        f"| Mean Cost / Briefing | ${summary['mean_cost_usd']:.6f} | <= ${meta['max_cost_usd']:.4f} | {'PASS' if gates['mean_cost_usd']['passed'] else 'FAIL'} |",
        f"| Cross-Persona Differentiation | Overlap {diff['lexical_overlap_ratio']:.3f} | Distinct (<0.70) | {'PASS' if gates['persona_differentiation']['passed'] else 'FAIL'} |",
        "",
        "## 2. Style-Matching Rubric by Persona",
        "",
        "| Persona | Tone (1–5) | Greeting/Sign-off (1–5) | Grounding (1–5) | CTA (1–5) | Min (1–5) | Overall (1–5) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]

    for p_id, p_stats in report["persona_style_scores"].items():
        lines.append(
            f"| `{p_id}` ({p_stats['sdr_name']}) | {p_stats['tone_alignment']:.2f} | "
            f"{p_stats['greeting_signoff_fidelity']:.2f} | {p_stats['personalization_grounding']:.2f} | "
            f"{p_stats['cta_clarity']:.2f} | {p_stats['min_overall_score']:.2f} | **{p_stats['overall_score']:.2f}** |"
        )

    lines.extend(
        [
            "",
            "## 3. Latency, Token Usage, Cost & Tool Telemetry",
            "",
            f"- **End-to-End Mean Latency:** `{tel['mean_total_latency_ms']:.1f} ms` (P95: `{tel['p95_total_latency_ms']:.1f} ms` / `{tel['p95_total_latency_seconds']:.3f}s`)",
            f"- **Avg Tokens / Briefing:** `{tel['avg_total_tokens']:.0f}` (prompt: `{tel['avg_prompt_tokens']:.0f}`, output: `{tel['avg_candidates_tokens']:.0f}`)",
            f"- **Estimated Cost / Briefing:** `${tel['avg_cost_per_briefing_usd']:.6f}` (~`${tel['projected_cost_per_1000_briefings_usd']:.2f}` per 1,000 briefings)",
            f"- **Avg Tool Calls / Run:** `{tel['avg_mcp_tool_calls_per_run']:.1f}`",
            "",
            "| Agent | Mean Latency (ms) | P95 Latency (ms) | Avg Tokens | Est. Cost (USD) | Avg Tool Calls |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )

    for agent_name, a_tel in tel["agents"].items():
        lines.append(
            f"| `{agent_name}` | {a_tel['mean_latency_ms']:.1f} | {a_tel['p95_latency_ms']:.1f} | "
            f"{a_tel['avg_total_tokens']:.0f} | ${a_tel['avg_cost_usd']:.6f} | {a_tel['avg_mcp_tool_calls']:.1f} |"
        )

    return "\n".join(lines) + "\n"


async def run_evaluation(
    eval_mode: str = "replay",
    personas: list[str] | None = None,
    top_n: int = 3,
    runs_per_persona: int = 1,
    judge_model: str | None = None,
    output_dir: Path | None = None,
    search_mode: str = "mock",
    *,
    dataset_path: str | Path | None = None,
    max_p95_latency: float | None = None,
    max_cost_usd: float = 0.05,
) -> dict[str, Any]:
    """
    Execute the DealPilot evaluation suite without mutating `os.environ`.
    Enforces hard CI regression gates and writes JSON + Markdown reports strictly to `output_dir`.
    """
    settings = get_settings()
    resolved_personas = list(personas) if personas else ["sdr_001", "sdr_002"]
    resolved_output_dir = (output_dir or (PROJECT_ROOT / "eval" / "results")).resolve()
    resolved_output_dir.mkdir(parents=True, exist_ok=True)

    normalized_mode = eval_mode.strip().lower()
    if normalized_mode == "mock":
        log_warning("eval_mode='mock' is deprecated; routing to real ADK 'replay' mode.")
        normalized_mode = "replay"
    if normalized_mode not in {"replay", "live", "demo"}:
        raise ValueError(f"Unsupported eval_mode: {eval_mode!r}. Expected replay, live, or demo.")

    resolved_judge_model = (judge_model or settings.eval_judge_model).strip()
    resolved_max_p95 = (
        float(max_p95_latency)
        if max_p95_latency is not None
        else (60.0 if normalized_mode == "live" else 30.0)
    )

    if dataset_path is not None:
        resolved_dataset = Path(dataset_path)
        if not resolved_dataset.is_absolute():
            resolved_dataset = (PROJECT_ROOT / resolved_dataset).resolve()
    elif normalized_mode == "demo":
        resolved_dataset = (PROJECT_ROOT / settings.crm_csv_path).resolve()
    else:
        resolved_dataset = DEFAULT_HOLDOUT_DATASET.resolve()

    if not resolved_dataset.is_file():
        raise FileNotFoundError(f"Evaluation dataset not found: {resolved_dataset}")

    suppressed_emails, suppressed_ids = _load_suppressed_from_csv(resolved_dataset)

    live_judge_client = None
    if normalized_mode == "live":
        live_judge_client = create_judge_client(api_key=settings.google_api_key_value)

    all_runs: list[dict[str, Any]] = []
    schema_checks_total = 0
    schema_checks_valid = 0
    constraint_checks_total = 0
    constraint_checks_passed = 0
    completed_runs = 0

    drafts_by_persona: dict[str, list[dict[str, Any]]] = {}
    persona_style_scores: dict[str, dict[str, Any]] = {}
    all_judge_results: list[StyleJudgeResult] = []
    run_details: list[dict[str, Any]] = []

    for sdr_id in resolved_personas:
        persona_judges: list[StyleJudgeResult] = []
        drafts_by_persona[sdr_id] = []
        sdr_name = sdr_id

        for run_idx in range(runs_per_persona):
            out_html = str(resolved_output_dir / f"eval_briefing_{sdr_id}_run{run_idx + 1}.html")

            if normalized_mode == "live":
                res = await run_live_adk_pipeline(
                    sdr_id=sdr_id,
                    csv_path=str(resolved_dataset),
                    top_n=top_n,
                    output_path=out_html,
                    recipient_email=settings.briefing_recipient_email,
                    model=settings.adk_model,
                    search_mode=search_mode,
                    integration_mode="mock",
                    dry_run=True,
                    allowed_output_dir=resolved_output_dir,
                )
            elif normalized_mode == "replay":
                replay_research = ReplayResearchAgent()
                replay_writer = ReplayWriterAgent(
                    after_agent_callback=writer_guardrail_callback,
                )
                res = await run_live_adk_pipeline(
                    sdr_id=sdr_id,
                    csv_path=str(resolved_dataset),
                    top_n=top_n,
                    output_path=out_html,
                    recipient_email=settings.briefing_recipient_email,
                    model=settings.adk_model,
                    search_mode=search_mode,
                    integration_mode="mock",
                    dry_run=True,
                    allowed_output_dir=resolved_output_dir,
                    research_agent_override=replay_research,
                    writer_agent_override=replay_writer,
                )
                _merge_replay_telemetry(res, replay_research, replay_writer)
            else:
                from scripts.demo_pipeline import run_mcp_demo_pipeline

                demo_html = str(
                    PROJECT_ROOT / "data" / "output" / f"demo_eval_{sdr_id}_run{run_idx + 1}.html"
                )
                res = await run_mcp_demo_pipeline(
                    sdr_id=sdr_id,
                    csv_path=str(resolved_dataset),
                    top_n=top_n,
                    output_path=demo_html,
                    recipient_email=settings.briefing_recipient_email,
                    search_mode=search_mode,
                    integration_mode="mock",
                    dry_run=True,
                )
                # Normalize offline mock source provenance markers from demo pipeline
                for r_item in (res.get("company_research") or {}).get("research_results", []):
                    if isinstance(r_item, dict):
                        r_item["sources"] = _normalize_offline_sources(
                            list(r_item.get("sources") or []),
                            str(r_item.get("search_mode") or "mock"),
                        )
                # Mirror demo HTML into output_dir so artifacts stay self-contained
                demo_src = Path(str(res.get("output_path") or demo_html))
                if demo_src.is_file():
                    Path(out_html).write_text(
                        demo_src.read_text(encoding="utf-8"), encoding="utf-8"
                    )
                    res["output_path"] = out_html
                    if isinstance(res.get("scheduler_result"), dict):
                        res["scheduler_result"]["briefing_html_path"] = out_html

            all_runs.append(res)
            sdr_name = str((res.get("sdr_profile") or {}).get("sdr_name", sdr_id))

            schema_results = validate_pipeline_schemas(res)
            schema_checks_total += len(schema_results)
            schema_checks_valid += sum(1 for c in schema_results if c.valid)

            constraint_results = evaluate_business_constraints(
                res,
                expected_top_n=top_n,
                suppressed_emails=suppressed_emails,
                suppressed_lead_ids=suppressed_ids,
            )
            constraint_checks_total += len(constraint_results)
            constraint_checks_passed += sum(1 for c in constraint_results if c.passed)

            if all(c.valid for c in schema_results) and Path(out_html).is_file():
                completed_runs += 1

            research_list = (res.get("company_research") or {}).get("research_results", [])
            research_map = {
                str(r.get("company", "")).lower().strip(): r
                for r in research_list
                if isinstance(r, dict)
            }
            drafts = (res.get("email_drafts") or {}).get("drafts", [])
            drafts_by_persona[sdr_id].extend(drafts)

            draft_judges: list[dict[str, Any]] = []
            for d in drafts:
                c_key = str(d.get("company", "")).lower().strip()
                c_res = research_map.get(c_key, {})
                if normalized_mode == "live":
                    j = await evaluate_style_live(
                        draft=d,
                        sdr_profile=res["sdr_profile"],
                        company_research=c_res,
                        judge_model=resolved_judge_model,
                        client=live_judge_client,
                        generator_model=settings.adk_model,
                        settings=settings,
                    )
                else:
                    j = evaluate_style_deterministic(
                        draft=d,
                        sdr_profile=res["sdr_profile"],
                        company_research=c_res,
                    )
                persona_judges.append(j)
                all_judge_results.append(j)
                draft_judges.append({"company": d.get("company"), **j.model_dump()})

            run_details.append(
                {
                    "sdr_id": sdr_id,
                    "run_index": run_idx + 1,
                    "schema_checks": [c.model_dump() for c in schema_results],
                    "constraint_checks": [c.model_dump() for c in constraint_results],
                    "style_judgments": draft_judges,
                    "prompt_hashes": res.get("prompt_hashes") or {},
                    "telemetry": res.get("telemetry"),
                }
            )

        n_j = max(1, len(persona_judges))
        persona_style_scores[sdr_id] = {
            "sdr_name": sdr_name,
            "drafts_evaluated": len(persona_judges),
            "tone_alignment": round(sum(j.tone_alignment for j in persona_judges) / n_j, 2),
            "greeting_signoff_fidelity": round(
                sum(j.greeting_signoff_fidelity for j in persona_judges) / n_j, 2
            ),
            "personalization_grounding": round(
                sum(j.personalization_grounding for j in persona_judges) / n_j, 2
            ),
            "cta_clarity": round(sum(j.cta_clarity for j in persona_judges) / n_j, 2),
            "min_overall_score": round(
                min((j.overall_score for j in persona_judges), default=0.0), 2
            ),
            "overall_score": round(sum(j.overall_score for j in persona_judges) / n_j, 2),
        }

    diff_result = evaluate_persona_differentiation(drafts_by_persona)
    telemetry_summary = summarize_telemetry(all_runs, settings)
    calibration_summary = calibrate_deterministic_judge() if normalized_mode != "live" else None

    schema_validity_rate = round(schema_checks_valid / max(1, schema_checks_total), 4)
    constraint_pass_rate = round(constraint_checks_passed / max(1, constraint_checks_total), 4)
    completion_rate = round(completed_runs / max(1, len(all_runs)), 4)
    min_draft_style_score = round(min((j.overall_score for j in all_judge_results), default=0.0), 2)
    mean_style_score = round(
        sum(j.overall_score for j in all_judge_results) / max(1, len(all_judge_results)),
        2,
    )
    p95_latency_seconds = float(telemetry_summary["p95_total_latency_seconds"])
    mean_cost_usd = float(telemetry_summary["avg_cost_per_briefing_usd"])
    judge_cost_usd = round(sum(j.estimated_cost_usd for j in all_judge_results), 6)
    judge_error_count = sum(1 for j in all_judge_results if j.judge_error)

    persona_diff_passed = len(resolved_personas) < 2 or diff_result.is_distinct

    gates: dict[str, dict[str, Any]] = {
        "schema_validity_rate": {
            "value": schema_validity_rate,
            "threshold": 1.0,
            "passed": schema_validity_rate == 1.0,
        },
        "constraint_pass_rate": {
            "value": constraint_pass_rate,
            "threshold": 1.0,
            "passed": constraint_pass_rate == 1.0,
        },
        "min_draft_style_score": {
            "value": min_draft_style_score,
            "threshold": 3.0,
            "passed": bool(all_judge_results) and min_draft_style_score >= 3.0,
        },
        "mean_style_score": {
            "value": mean_style_score,
            "threshold": 4.0,
            "passed": bool(all_judge_results) and mean_style_score >= 4.0,
        },
        "p95_latency_seconds": {
            "value": p95_latency_seconds,
            "threshold": resolved_max_p95,
            "passed": p95_latency_seconds <= resolved_max_p95,
        },
        "mean_cost_usd": {
            "value": mean_cost_usd,
            "threshold": max_cost_usd,
            "passed": mean_cost_usd <= max_cost_usd,
        },
        "persona_differentiation": {
            "value": diff_result.is_distinct,
            "threshold": True,
            "passed": persona_diff_passed,
        },
    }

    passed = all(g["passed"] for g in gates.values()) and completion_rate == 1.0

    report: dict[str, Any] = {
        "metadata": {
            "timestamp": datetime.now(UTC).isoformat(),
            "eval_mode": normalized_mode,
            "search_mode": search_mode,
            "dataset": str(resolved_dataset),
            "model": (
                settings.adk_model if normalized_mode == "live" else f"adk-{normalized_mode}"
            ),
            "judge_model": (
                resolved_judge_model if normalized_mode == "live" else "deterministic-rubric"
            ),
            "personas": resolved_personas,
            "top_n": top_n,
            "runs_per_persona": runs_per_persona,
            "max_p95_latency_seconds": resolved_max_p95,
            "max_cost_usd": max_cost_usd,
        },
        "passed": passed,
        "gates": gates,
        "summary": {
            "schema_valid_rate": schema_validity_rate,
            "schema_validity_rate": schema_validity_rate,
            "constraint_pass_rate": constraint_pass_rate,
            "completion_rate": completion_rate,
            "min_draft_style_score": min_draft_style_score,
            "mean_style_score": mean_style_score,
            "p95_latency_seconds": p95_latency_seconds,
            "mean_cost_usd": mean_cost_usd,
            "judge_cost_usd": judge_cost_usd,
            "judge_error_count": judge_error_count,
            "persona_differentiation_passed": persona_diff_passed,
        },
        "persona_style_scores": persona_style_scores,
        "persona_differentiation": diff_result.model_dump(),
        "judge_calibration": calibration_summary,
        "telemetry": telemetry_summary,
        "runs": run_details,
    }

    ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    json_path = resolved_output_dir / f"eval_report_{normalized_mode}_{ts}.json"
    latest_json_path = resolved_output_dir / "latest_report.json"
    md_path = resolved_output_dir / "latest_summary.md"

    json_text = json.dumps(report, ensure_ascii=False, indent=2)
    json_path.write_text(json_text, encoding="utf-8")
    latest_json_path.write_text(json_text, encoding="utf-8")

    md_text = _render_markdown_summary(report)
    md_path.write_text(md_text, encoding="utf-8")
    report["artifacts"] = {
        "json_path": str(json_path),
        "latest_json_path": str(latest_json_path),
        "markdown_path": str(md_path),
    }
    return report


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    settings = get_settings()
    parser = argparse.ArgumentParser(
        description="DealPilot Decontaminated Agent Evaluation Suite (Replay / Live / Demo)"
    )
    parser.add_argument(
        "--mode",
        choices=["replay", "live", "demo", "mock"],
        default="replay",
        help="Evaluation mode: replay (default offline real ADK pipeline), live (Gemini API + LLM Judge), or demo (FastMCP demo CLI)",
    )
    parser.add_argument(
        "--dataset",
        type=str,
        default=str(DEFAULT_HOLDOUT_DATASET),
        help="Path to evaluation CRM CSV dataset (defaults to eval/datasets/holdout_leads.csv)",
    )
    parser.add_argument(
        "--personas",
        nargs="+",
        default=["sdr_001", "sdr_002"],
        help="SDR persona IDs to evaluate",
    )
    parser.add_argument("--top-n", type=int, default=3, help="Top-N leads per run")
    parser.add_argument("--runs", type=int, default=1, help="Runs per persona")
    parser.add_argument(
        "--judge-model",
        type=str,
        default=settings.eval_judge_model,
        help="Gemini model used for LLM-as-a-Judge in live mode",
    )
    parser.add_argument(
        "--search-mode",
        choices=["auto", "live", "mock"],
        default="mock",
        help="Search mode passed via pipeline args (default: mock for repeatable offline runs)",
    )
    parser.add_argument(
        "--max-p95-latency",
        type=float,
        default=None,
        help="Maximum allowed P95 end-to-end latency in seconds (default: 30.0 replay / 60.0 live)",
    )
    parser.add_argument(
        "--max-cost-usd",
        type=float,
        default=0.05,
        help="Maximum allowed mean USD cost per briefing (default: 0.05)",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=str(PROJECT_ROOT / "eval" / "results"),
        help="Directory to write JSON, Markdown, and HTML evaluation outputs",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.mode == "live":
        settings = get_settings()
        if not (
            settings.google_api_key_value
            or os.getenv("GEMINI_API_KEY", "").strip()
            or os.getenv("GOOGLE_API_KEY", "").strip()
        ):
            print(
                "ERROR: --mode live requires GOOGLE_API_KEY or GEMINI_API_KEY. "
                "Use --mode replay for offline CI verification.",
                file=sys.stderr,
            )
            return 1

    report = asyncio.run(
        run_evaluation(
            eval_mode=args.mode,
            personas=args.personas,
            top_n=args.top_n,
            runs_per_persona=args.runs,
            judge_model=args.judge_model,
            output_dir=Path(args.output_dir),
            search_mode=args.search_mode,
            dataset_path=Path(args.dataset),
            max_p95_latency=args.max_p95_latency,
            max_cost_usd=args.max_cost_usd,
        )
    )

    md_text = Path(report["artifacts"]["markdown_path"]).read_text(encoding="utf-8")
    print(md_text)
    print(f"Saved JSON report: {report['artifacts']['json_path']}")
    print(f"Saved Markdown summary: {report['artifacts']['markdown_path']}")
    return 0 if report["passed"] else 1


__all__ = [
    "DEFAULT_HOLDOUT_DATASET",
    "ReplayResearchAgent",
    "ReplayWriterAgent",
    "main",
    "parse_args",
    "run_evaluation",
]


if __name__ == "__main__":
    raise SystemExit(main())
