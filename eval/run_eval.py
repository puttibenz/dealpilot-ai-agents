"""
DealPilot Agent Evaluation Runner
Evaluates:
  1. Schema Validity & Business Constraints
  2. Style-Matching (LLM-as-a-Judge in live mode / deterministic rubric in mock mode)
  3. Cross-Persona Differentiation (sdr_001 vs sdr_002)
  4. Per-Agent Latency, Token Usage, USD Cost, and MCP Telemetry
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from config import PROJECT_ROOT, get_settings
from eval.judge import (
    StyleJudgeResult,
    evaluate_persona_differentiation,
    evaluate_style_deterministic,
    evaluate_style_live,
)
from eval.metrics import (
    evaluate_business_constraints,
    summarize_telemetry,
    validate_pipeline_schemas,
)
from main import run_live_adk_pipeline, run_mcp_demo_pipeline


def _render_markdown_summary(report: Dict[str, Any]) -> str:
    meta = report["metadata"]
    summary = report["summary"]
    tel = report["telemetry"]
    diff = report["persona_differentiation"]

    lines = [
        "# DealPilot Agent Evaluation Report",
        "",
        f"- **Timestamp:** `{meta['timestamp']}`",
        f"- **Eval Mode:** `{meta['eval_mode']}` | **Search Mode:** `{meta['search_mode']}` | **Model:** `{meta['model']}`",
        f"- **Overall Verdict:** **{'PASS' if report['passed'] else 'FAIL'}**",
        "",
        "## 1. Overall Quality & Compliance Summary",
        "",
        "| Metric | Value | Threshold | Status |",
        "|---|---:|---:|:---:|",
        f"| Schema Validity Rate | {summary['schema_valid_rate'] * 100:.1f}% | 100.0% | {'PASS' if summary['schema_valid_rate'] >= 1.0 else 'FAIL'} |",
        f"| Business Constraint Compliance | {summary['constraint_pass_rate'] * 100:.1f}% | >= 90.0% | {'PASS' if summary['constraint_pass_rate'] >= 0.9 else 'FAIL'} |",
        f"| Pipeline Completion Rate | {summary['completion_rate'] * 100:.1f}% | 100.0% | {'PASS' if summary['completion_rate'] >= 1.0 else 'FAIL'} |",
        f"| Mean Style-Match Score (1–5) | {summary['mean_style_score']:.2f} / 5.0 | >= 4.00 | {'PASS' if summary['mean_style_score'] >= 4.0 else 'FAIL'} |",
        f"| Cross-Persona Differentiation | Overlap {diff['lexical_overlap_ratio']:.3f} | Distinct (<0.70) | {'PASS' if diff['is_distinct'] else 'FAIL'} |",
        "",
        "## 2. Style-Matching Rubric by Persona",
        "",
        "| Persona | Tone (1–5) | Greeting/Sign-off (1–5) | Grounding (1–5) | CTA (1–5) | Overall (1–5) |",
        "|---|---:|---:|---:|---:|---:|",
    ]

    for p_id, p_stats in report["persona_style_scores"].items():
        lines.append(
            f"| `{p_id}` ({p_stats['sdr_name']}) | {p_stats['tone_alignment']:.2f} | "
            f"{p_stats['greeting_signoff_fidelity']:.2f} | {p_stats['personalization_grounding']:.2f} | "
            f"{p_stats['cta_clarity']:.2f} | **{p_stats['overall_score']:.2f}** |"
        )

    lines.extend(
        [
            "",
            "## 3. Latency, Token Usage, Cost & MCP Telemetry",
            "",
            f"- **End-to-End Mean Latency:** `{tel['mean_total_latency_ms']:.1f} ms` (P95: `{tel['p95_total_latency_ms']:.1f} ms`)",
            f"- **Avg Tokens / Briefing:** `{tel['avg_total_tokens']:.0f}` (prompt: `{tel['avg_prompt_tokens']:.0f}`, output: `{tel['avg_candidates_tokens']:.0f}`)",
            f"- **Estimated Cost / Briefing:** `${tel['avg_cost_per_briefing_usd']:.6f}` (~`${tel['projected_cost_per_1000_briefings_usd']:.2f}` per 1,000 briefings)",
            f"- **Avg MCP Tool Calls / Run:** `{tel['avg_mcp_tool_calls_per_run']:.1f}`",
            "",
            "| Agent | Mean Latency (ms) | P95 Latency (ms) | Avg Tokens | Est. Cost (USD) | Avg MCP Calls |",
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
    eval_mode: str,
    personas: List[str],
    top_n: int,
    runs_per_persona: int,
    judge_model: str,
    output_dir: Path,
    search_mode: str,
) -> Dict[str, Any]:
    settings = get_settings()
    os.environ["SEARCH_MODE"] = search_mode
    os.environ["INTEGRATION_MODE"] = "mock"

    all_runs: List[Dict[str, Any]] = []
    schema_checks_total = 0
    schema_checks_valid = 0
    constraint_checks_total = 0
    constraint_checks_passed = 0
    completed_runs = 0

    drafts_by_persona: Dict[str, List[Dict[str, Any]]] = {}
    persona_style_scores: Dict[str, Dict[str, Any]] = {}
    all_judge_results: List[StyleJudgeResult] = []
    run_details: List[Dict[str, Any]] = []

    for sdr_id in personas:
        persona_judges: List[StyleJudgeResult] = []
        sdr_name = sdr_id
        for run_idx in range(runs_per_persona):
            out_html = str(output_dir / f"eval_briefing_{sdr_id}_run{run_idx + 1}.html")
            if eval_mode == "live":
                res = await run_live_adk_pipeline(
                    sdr_id=sdr_id,
                    csv_path=settings.crm_csv_path,
                    top_n=top_n,
                    output_path=out_html,
                    recipient_email=settings.briefing_recipient_email,
                    model=settings.adk_model,
                )
            else:
                res = await run_mcp_demo_pipeline(
                    sdr_id=sdr_id,
                    csv_path=settings.crm_csv_path,
                    top_n=top_n,
                    output_path=out_html,
                    recipient_email=settings.briefing_recipient_email,
                )

            all_runs.append(res)
            sdr_name = str((res.get("sdr_profile") or {}).get("sdr_name", sdr_id))

            schema_results = validate_pipeline_schemas(res)
            schema_checks_total += len(schema_results)
            schema_checks_valid += sum(1 for c in schema_results if c.valid)

            constraint_results = evaluate_business_constraints(res, expected_top_n=top_n)
            constraint_checks_total += len(constraint_results)
            constraint_checks_passed += sum(1 for c in constraint_results if c.passed)

            if all(c.valid for c in schema_results) and Path(out_html).exists():
                completed_runs += 1

            research_list = (res.get("company_research") or {}).get("research_results", [])
            research_map = {
                str(r.get("company", "")).lower().strip(): r for r in research_list
            }
            drafts = (res.get("email_drafts") or {}).get("drafts", [])
            if run_idx == 0:
                drafts_by_persona[sdr_id] = drafts

            draft_judges = []
            for d in drafts:
                c_key = str(d.get("company", "")).lower().strip()
                c_res = research_map.get(c_key, {})
                if eval_mode == "live":
                    j = evaluate_style_live(
                        draft=d,
                        sdr_profile=res["sdr_profile"],
                        company_research=c_res,
                        judge_model=judge_model,
                        api_key=settings.google_api_key,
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
            "overall_score": round(sum(j.overall_score for j in persona_judges) / n_j, 2),
        }

    diff_result = evaluate_persona_differentiation(drafts_by_persona)
    telemetry_summary = summarize_telemetry(all_runs, settings)

    schema_valid_rate = round(schema_checks_valid / max(1, schema_checks_total), 4)
    constraint_pass_rate = round(
        constraint_checks_passed / max(1, constraint_checks_total), 4
    )
    completion_rate = round(completed_runs / max(1, len(all_runs)), 4)
    mean_style_score = round(
        sum(j.overall_score for j in all_judge_results) / max(1, len(all_judge_results)),
        2,
    )

    passed = (
        schema_valid_rate >= 1.0
        and constraint_pass_rate >= 0.90
        and completion_rate >= 1.0
        and mean_style_score >= 4.0
        and (len(personas) < 2 or diff_result.is_distinct)
    )

    report: Dict[str, Any] = {
        "metadata": {
            "timestamp": datetime.now().isoformat(),
            "eval_mode": eval_mode,
            "search_mode": search_mode,
            "model": settings.adk_model if eval_mode == "live" else "deterministic-mcp-demo",
            "judge_model": judge_model if eval_mode == "live" else "deterministic-rubric",
            "personas": personas,
            "top_n": top_n,
            "runs_per_persona": runs_per_persona,
        },
        "passed": passed,
        "summary": {
            "schema_valid_rate": schema_valid_rate,
            "constraint_pass_rate": constraint_pass_rate,
            "completion_rate": completion_rate,
            "mean_style_score": mean_style_score,
        },
        "persona_style_scores": persona_style_scores,
        "persona_differentiation": diff_result.model_dump(),
        "telemetry": telemetry_summary,
        "runs": run_details,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = output_dir / f"eval_report_{eval_mode}_{ts}.json"
    latest_json_path = output_dir / "latest_report.json"
    md_path = output_dir / "latest_summary.md"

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


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    settings = get_settings()
    parser = argparse.ArgumentParser(
        description="DealPilot Agent Evaluation Suite (Schema + Style Judge + Latency/Cost)"
    )
    parser.add_argument(
        "--mode",
        choices=["live", "mock"],
        default="live",
        help="Evaluation mode: live (Gemini ADK + LLM Judge) or mock (real FastMCP stdio + deterministic judge)",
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
        help="Search mode during eval (defaults to mock for repeatable eval runs; pass auto/live to test live search)",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=str(PROJECT_ROOT / "eval" / "results"),
        help="Directory to write JSON and Markdown evaluation summaries",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.mode == "live":
        settings = get_settings()
        if not (
            settings.google_api_key
            or os.getenv("GEMINI_API_KEY", "").strip()
            or os.getenv("GOOGLE_API_KEY", "").strip()
        ):
            print(
                "ERROR: --mode live requires GOOGLE_API_KEY or GEMINI_API_KEY. Use --mode mock for offline CI verification.",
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
        )
    )

    md_text = Path(report["artifacts"]["markdown_path"]).read_text(encoding="utf-8")
    print(md_text)
    print(f"Saved JSON report: {report['artifacts']['json_path']}")
    print(f"Saved Markdown summary: {report['artifacts']['markdown_path']}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
