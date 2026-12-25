"""
Tests for CLI Entry Point (`main.py`):
- `parse_args` & CLI argument validation (`--top-n 0`, invalid email, path traversal, unknown SDR)
- `--dry-run` execution & PII-free `--metrics-out` verification
- Non-zero exit codes on stage failure & cancellation
- `run_pipeline_job` DB status transitions (`running -> pending_approval / completed / failed / cancelled`).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import main as main_mod
from db.models import PipelineRun, RunLog
from eval.run_eval import ReplayResearchAgent, ReplayWriterAgent
from models.schemas import PipelineRunStatus
from services.artifact_store import LocalArtifactStore


def _fake_pipeline_result(tmp_path: Path, *, with_approvals: bool = True) -> dict[str, Any]:
    return {
        "run_id": "run_cli_12345",
        "status": (
            PipelineRunStatus.PENDING_APPROVAL.value
            if with_approvals
            else PipelineRunStatus.COMPLETED.value
        ),
        "mode": "dry_run",
        "model": "gemini-3.5-flash-lite",
        "sdr_id": "sdr_001",
        "dry_run": True,
        "use_mcp": False,
        "stage_schema_valid": True,
        "stage_counts": {
            "ranked_leads": 2,
            "companies_researched": 2,
            "email_drafts": 2,
            "scheduled_events": 8,
            "pending_approvals": 4 if with_approvals else 0,
        },
        # Include sensitive prospect PII in full result to verify metrics export strips it!
        "ranked_leads": {
            "ranked_leads": [
                {
                    "lead": {
                        "id": "lead_001",
                        "name": "Secret Prospect Elena",
                        "company": "Stripe",
                        "email": "secret.elena@stripe-private.example",
                        "notes": "Super confidential internal CRM note",
                    }
                }
            ]
        },
        "email_drafts": {
            "drafts": [
                {
                    "lead_id": "lead_001",
                    "body": "UNIQUE_PRIVATE_EMAIL_BODY_TOKEN_XYZ",
                }
            ]
        },
        "scheduler_result": {
            "briefing_mode": "dry_run",
            "briefing_html_path": str(tmp_path / "briefing.html"),
        },
        "briefing_html_path": str(tmp_path / "briefing.html"),
        "briefing_artifact_uri": str(tmp_path / "briefing.html"),
        "briefing_sent": False,
        "briefing_mode": "dry_run",
        "pending_approval_ids": ["ap_1", "ap_2"] if with_approvals else [],
        "prompt_hashes": {"writer_agent_prompt": "a" * 64},
        "guardrail_warnings": [],
        "metrics": {
            "run_id": "run_cli_12345",
            "sdr_id": "sdr_001",
            "total_latency_seconds": 1.23,
            "agent_latencies_seconds": {"crm_agent": 0.05},
            "prompt_tokens": 100,
            "candidates_tokens": 50,
            "total_tokens": 150,
            "estimated_cost_usd": 0.000155,
            "prompt_hashes": {"writer_agent_prompt": "a" * 64},
            "agent_usage": {},
        },
        "telemetry": {
            "total_latency_ms": 1230.0,
            "trace_id": "trace_abc123",
        },
    }


def test_parse_args_defaults_and_overrides() -> None:
    """Verify CLI parser defaults and explicit flag overrides."""
    default_args = main_mod.parse_args([])
    assert default_args.sdr_id == "sdr_001"
    assert default_args.top_n == 5
    assert default_args.dry_run is False
    assert default_args.use_mcp is False
    assert default_args.no_send_briefing is False

    custom_args = main_mod.parse_args(
        [
            "--sdr-id",
            "sdr_002",
            "--top-n",
            "3",
            "--search-mode",
            "mock",
            "--integration-mode",
            "mock",
            "--dry-run",
            "--use-mcp",
            "--no-send-briefing",
            "--metrics-out",
            "out/metrics.json",
        ]
    )
    assert custom_args.sdr_id == "sdr_002"
    assert custom_args.top_n == 3
    assert custom_args.search_mode == "mock"
    assert custom_args.integration_mode == "mock"
    assert custom_args.dry_run is True
    assert custom_args.use_mcp is True
    assert custom_args.no_send_briefing is True
    assert custom_args.metrics_out == "out/metrics.json"


def test_cli_validation_rejects_bad_arguments() -> None:
    """Verify invalid --top-n, email, output/csv traversal, unknown SDR, and missing CSV fail closed."""
    assert main_mod.main(["--top-n", "0"]) == 2
    assert main_mod.main(["--recipient-email", "not-an-email"]) == 2
    assert main_mod.main(["--output", "../escape.html"]) == 2
    assert main_mod.main(["--csv", "../config.py"]) == 2
    assert main_mod.main(["--sdr-id", "sdr_does_not_exist"]) == 2
    assert main_mod.main(["--csv", "data/nonexistent_leads_file.csv"]) == 1


def test_cli_dry_run_and_pii_free_metrics_out_and_failure_exit_codes(
    tmp_path: Path,
) -> None:
    """Verify --dry-run writes PII-free --metrics-out JSON and stage errors return non-zero exit codes."""
    metrics_file = tmp_path / "metrics" / "run_metrics.json"
    fake_res = _fake_pipeline_result(tmp_path)

    with patch.object(
        main_mod, "run_live_adk_pipeline", new=AsyncMock(return_value=fake_res)
    ) as mock_run:
        code = main_mod.main(
            [
                "--sdr-id",
                "sdr_001",
                "--csv",
                "data/mock_crm.csv",
                "--top-n",
                "2",
                "--output",
                "data/briefing_sdr001.html",
                "--dry-run",
                "--no-send-briefing",
                "--metrics-out",
                str(metrics_file),
            ]
        )

    assert code == 0
    assert mock_run.await_count == 1
    assert mock_run.call_args.kwargs["dry_run"] is True
    assert mock_run.call_args.kwargs["auto_send_briefing"] is False

    assert metrics_file.is_file()
    raw_metrics_text = metrics_file.read_text(encoding="utf-8")
    # Strict PII-free check: zero prospect emails, contact names, CRM notes, or bodies!
    assert "secret.elena@stripe-private.example" not in raw_metrics_text
    assert "Secret Prospect Elena" not in raw_metrics_text
    assert "Super confidential internal CRM note" not in raw_metrics_text
    assert "UNIQUE_PRIVATE_EMAIL_BODY_TOKEN_XYZ" not in raw_metrics_text

    parsed = json.loads(raw_metrics_text)
    assert parsed["run_id"] == "run_cli_12345"
    assert parsed["stage_counts"]["ranked_leads"] == 2
    assert parsed["metrics"]["total_tokens"] == 150

    # Stage failure returns non-zero exit code 1
    with patch.object(
        main_mod,
        "run_live_adk_pipeline",
        new=AsyncMock(side_effect=RuntimeError("Stage 2 exploded")),
    ):
        assert main_mod.main(["--dry-run"]) == 1

    # KeyboardInterrupt / CancelledError returns 130
    with patch.object(
        main_mod,
        "run_live_adk_pipeline",
        new=AsyncMock(side_effect=asyncio.CancelledError()),
    ):
        assert main_mod.main(["--dry-run"]) == 130


@pytest.mark.asyncio
async def test_run_pipeline_job_db_status_transitions(
    db_session: Session, sample_leads_csv: Path, tmp_path: Path
) -> None:
    """Verify run_pipeline_job transitions PipelineRun: running -> pending_approval, completed, failed, cancelled."""
    store = LocalArtifactStore(tmp_path / "artifacts")

    # 1. queued -> running -> pending_approval (real Replay agents + DB session creates approvals)
    run_pending = PipelineRun(run_id="job_pending_01", sdr_id="sdr_001", status="queued")
    db_session.add(run_pending)
    db_session.flush()

    res_pending = await main_mod.run_pipeline_job(
        "job_pending_01",
        {
            "sdr_id": "sdr_001",
            "csv_path": str(sample_leads_csv),
            "top_n": 2,
            "search_mode": "mock",
            "integration_mode": "mock",
            "dry_run": True,
            "output_path": "briefing_pending.html",
        },
        db_session=db_session,
        artifact_store=store,
        research_agent_override=ReplayResearchAgent(),
        writer_agent_override=ReplayWriterAgent(),
    )
    assert res_pending["status"] == PipelineRunStatus.PENDING_APPROVAL.value
    refreshed_pending = db_session.get(PipelineRun, "job_pending_01")
    assert refreshed_pending is not None
    assert refreshed_pending.status == PipelineRunStatus.PENDING_APPROVAL.value
    assert refreshed_pending.started_at is not None
    assert refreshed_pending.finished_at is not None
    assert refreshed_pending.metrics_json is not None
    assert refreshed_pending.briefing_artifact_uri is not None

    # 2. queued -> running -> completed (when no pending approvals returned)
    run_done = PipelineRun(run_id="job_done_02", sdr_id="sdr_001", status="queued")
    db_session.add(run_done)
    db_session.flush()

    with patch.object(
        main_mod,
        "run_live_adk_pipeline",
        new=AsyncMock(return_value=_fake_pipeline_result(tmp_path, with_approvals=False)),
    ):
        res_done = await main_mod.run_pipeline_job(
            "job_done_02", {"sdr_id": "sdr_001"}, db_session=db_session
        )
    assert res_done["status"] == PipelineRunStatus.COMPLETED.value
    assert db_session.get(PipelineRun, "job_done_02").status == PipelineRunStatus.COMPLETED.value  # type: ignore[union-attr]

    # 3. queued -> running -> failed (error_message PII-redacted)
    run_fail = PipelineRun(run_id="job_fail_03", sdr_id="sdr_001", status="queued")
    db_session.add(run_fail)
    db_session.flush()

    fake_err_key = "AIza" + "SySecret123456789012345678"
    with patch.object(
        main_mod,
        "run_live_adk_pipeline",
        new=AsyncMock(
            side_effect=RuntimeError(f"Boom for alice@secret.example key {fake_err_key}")
        ),
    ):
        with pytest.raises(RuntimeError, match="Boom"):
            await main_mod.run_pipeline_job(
                "job_fail_03", {"sdr_id": "sdr_001"}, db_session=db_session
            )
    failed_row = db_session.get(PipelineRun, "job_fail_03")
    assert failed_row is not None
    assert failed_row.status == PipelineRunStatus.FAILED.value
    assert failed_row.error_message is not None
    assert "alice@secret.example" not in failed_row.error_message
    assert "[REDACTED_EMAIL]" in failed_row.error_message
    assert "[REDACTED_API_KEY]" in failed_row.error_message

    fail_logs = list(db_session.scalars(select(RunLog).where(RunLog.run_id == "job_fail_03")).all())
    assert any(log.level == "ERROR" for log in fail_logs)

    # 4. queued -> running -> cancelled on asyncio.CancelledError
    run_cancel = PipelineRun(run_id="job_cancel_04", sdr_id="sdr_001", status="queued")
    db_session.add(run_cancel)
    db_session.flush()

    with patch.object(
        main_mod,
        "run_live_adk_pipeline",
        new=AsyncMock(side_effect=asyncio.CancelledError()),
    ):
        with pytest.raises(asyncio.CancelledError):
            await main_mod.run_pipeline_job(
                "job_cancel_04", {"sdr_id": "sdr_001"}, db_session=db_session
            )
    cancelled_row = db_session.get(PipelineRun, "job_cancel_04")
    assert cancelled_row is not None
    assert cancelled_row.status == PipelineRunStatus.CANCELLED.value
