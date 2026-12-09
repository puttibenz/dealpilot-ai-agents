"""
Tests for DealPilot Agent Evaluation Suite (eval/run_eval.py --mode mock).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval.run_eval import run_evaluation


@pytest.mark.asyncio
async def test_evaluation_suite_mock_mode(tmp_path: Path):
    """Run full evaluation suite in deterministic mock mode over real FastMCP servers."""
    report = await run_evaluation(
        eval_mode="mock",
        personas=["sdr_001", "sdr_002"],
        top_n=3,
        runs_per_persona=1,
        judge_model="gemini-3.5-flash-lite",
        output_dir=tmp_path,
        search_mode="mock",
    )

    assert report["passed"] is True
    assert report["summary"]["schema_valid_rate"] == 1.0
    assert report["summary"]["constraint_pass_rate"] == 1.0
    assert report["summary"]["completion_rate"] == 1.0
    assert report["summary"]["mean_style_score"] >= 4.0
    assert report["persona_differentiation"]["is_distinct"] is True

    json_path = Path(report["artifacts"]["json_path"])
    md_path = Path(report["artifacts"]["markdown_path"])
    assert json_path.exists()
    assert md_path.exists()

    parsed = json.loads(json_path.read_text(encoding="utf-8"))
    assert set(parsed["persona_style_scores"].keys()) == {"sdr_001", "sdr_002"}
    assert parsed["telemetry"]["avg_mcp_tool_calls_per_run"] > 0
