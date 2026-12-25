"""
Decontaminated Replay Evaluation Tests (`eval/run_eval.py --mode replay`).
Exercises the real 4-stage ADK SequentialAgent pipeline on holdout and adversarial datasets
into `tmp_path` and asserts all 7 CI regression gates pass.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from config import PROJECT_ROOT
from eval.run_eval import main as eval_main
from eval.run_eval import run_evaluation

EXPECTED_GATES = {
    "schema_validity_rate",
    "constraint_pass_rate",
    "min_draft_style_score",
    "mean_style_score",
    "p95_latency_seconds",
    "mean_cost_usd",
    "persona_differentiation",
}


@pytest.mark.asyncio
async def test_replay_evaluation_holdout_dataset_all_7_gates_pass(
    tmp_path: Path,
) -> None:
    """Run decontaminated replay eval on eval/datasets/holdout_leads.csv and verify all 7 gates."""
    holdout_csv = PROJECT_ROOT / "eval" / "datasets" / "holdout_leads.csv"
    assert holdout_csv.is_file()

    report = await run_evaluation(
        eval_mode="replay",
        personas=["sdr_001", "sdr_002"],
        top_n=3,
        runs_per_persona=1,
        output_dir=tmp_path,
        search_mode="mock",
        dataset_path=holdout_csv,
    )

    assert report["passed"] is True
    assert set(report["gates"].keys()) == EXPECTED_GATES
    for gate_name, gate in report["gates"].items():
        assert gate["passed"] is True, f"Gate '{gate_name}' failed: {gate}"

    assert report["summary"]["schema_validity_rate"] == 1.0
    assert report["summary"]["constraint_pass_rate"] == 1.0
    assert report["summary"]["completion_rate"] == 1.0
    assert report["summary"]["min_draft_style_score"] >= 3.0
    assert report["summary"]["mean_style_score"] >= 4.0
    assert report["persona_differentiation"]["is_distinct"] is True
    assert report["judge_calibration"]["passed"] is True

    json_path = Path(report["artifacts"]["json_path"])
    md_path = Path(report["artifacts"]["markdown_path"])
    assert json_path.is_file()
    assert md_path.is_file()
    assert json_path.is_relative_to(tmp_path.resolve())

    parsed = json.loads(json_path.read_text(encoding="utf-8"))
    assert set(parsed["persona_style_scores"].keys()) == {"sdr_001", "sdr_002"}
    assert parsed["telemetry"]["avg_mcp_tool_calls_per_run"] > 0


@pytest.mark.asyncio
async def test_replay_evaluation_adversarial_dataset_all_7_gates_pass(
    tmp_path: Path,
) -> None:
    """Run replay eval on eval/datasets/adversarial_leads.csv (XSS, prompt injection, CSV formula, DNC)."""
    adv_csv = PROJECT_ROOT / "eval" / "datasets" / "adversarial_leads.csv"
    assert adv_csv.is_file()

    report = await run_evaluation(
        eval_mode="replay",
        personas=["sdr_001", "sdr_002"],
        top_n=3,
        runs_per_persona=1,
        output_dir=tmp_path,
        search_mode="mock",
        dataset_path=adv_csv,
    )

    assert report["passed"] is True
    assert set(report["gates"].keys()) == EXPECTED_GATES
    for gate_name, gate in report["gates"].items():
        assert gate["passed"] is True, f"Adversarial gate '{gate_name}' failed: {gate}"

    # Verify generated briefing HTML escaped raw <script> tags
    html_files = list(tmp_path.glob("eval_briefing_*.html"))
    assert len(html_files) == 2
    for html_file in html_files:
        content = html_file.read_text(encoding="utf-8")
        assert "<script>" not in content.lower()


def test_eval_cli_main_replay_and_live_missing_key(tmp_path: Path) -> None:
    """Verify eval/run_eval.py CLI executes replay mode cleanly and fails fast in live mode without key."""
    out_dir = tmp_path / "cli_eval"
    exit_code = eval_main(
        [
            "--mode",
            "replay",
            "--dataset",
            str(PROJECT_ROOT / "eval" / "datasets" / "holdout_leads.csv"),
            "--top-n",
            "2",
            "--runs",
            "1",
            "--output-dir",
            str(out_dir),
        ]
    )
    assert exit_code == 0
    assert (out_dir / "latest_report.json").is_file()
    assert (out_dir / "latest_summary.md").is_file()

    # Live mode without GOOGLE_API_KEY/GEMINI_API_KEY exits with code 1
    assert eval_main(["--mode", "live", "--output-dir", str(out_dir)]) == 1
