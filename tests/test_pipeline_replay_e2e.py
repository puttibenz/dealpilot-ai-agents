"""
Full End-to-End ADK SequentialAgent Replay Tests, PipelineTelemetry Precision & Partial-Chunk
Guards, BudgetExceededError Enforcement, DB RunLog + OutboundApproval Creation, and
Idempotent Briefing Delivery.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import main as main_mod
from agents.callbacks import PipelineTelemetry, safe_state_dict, writer_guardrail_callback
from config import Settings
from db.models import IdempotencyKey, OutboundApproval, PipelineRun, RunLog
from eval.run_eval import ReplayResearchAgent, ReplayWriterAgent
from models.schemas import BudgetExceededError, PipelineRunStatus
from services.artifact_store import LocalArtifactStore
from tools.email_tools import send_briefing_email


@pytest.mark.asyncio
async def test_full_sequential_agent_replay_e2e_db_approvals_and_idempotency(
    db_session: Session, sample_leads_csv: Path, tmp_path: Path
) -> None:
    """
    Execute the real 4-stage ADK SequentialAgent end-to-end:
    DeterministicCRMStage -> ReplayResearchAgent -> ReplayWriterAgent -> DeterministicBriefingStage
    Verifies DB RunLogs, OutboundApprovals, LocalArtifactStore HTML, and idempotent briefing delivery.
    """
    run_id = "e2e_replay_run_001"
    db_session.add(PipelineRun(run_id=run_id, sdr_id="sdr_001", status="running"))
    db_session.flush()

    store = LocalArtifactStore(tmp_path / "artifacts")

    with patch("agents.briefing_stage.send_briefing_email", wraps=send_briefing_email) as spy_send:
        result = await main_mod.run_live_adk_pipeline(
            sdr_id="sdr_001",
            csv_path=str(sample_leads_csv),
            top_n=2,
            output_path="briefing_e2e.html",
            recipient_email="somchai@example.com",
            run_id=run_id,
            search_mode="mock",
            integration_mode="mock",
            dry_run=False,
            auto_send_briefing=True,
            use_mcp=False,
            db_session=db_session,
            artifact_store=store,
            research_agent_override=ReplayResearchAgent(),
            writer_agent_override=ReplayWriterAgent(after_agent_callback=writer_guardrail_callback),
        )

        assert result["run_id"] == run_id
        assert result["status"] == PipelineRunStatus.PENDING_APPROVAL.value
        assert result["stage_schema_valid"] is True
        assert result["stage_counts"]["ranked_leads"] == 2
        assert result["stage_counts"]["companies_researched"] == 2
        assert result["stage_counts"]["email_drafts"] == 2
        assert result["stage_counts"]["scheduled_events"] == 8
        assert result["stage_counts"]["pending_approvals"] == 4
        assert result["briefing_sent"] is True
        assert result["briefing_mode"] == "mock"
        assert spy_send.call_count == 1

        # Verify persisted HTML artifact
        assert store.exists(result["briefing_artifact_uri"])
        html = store.read_html(result["briefing_artifact_uri"])
        assert "DealPilot Daily Sales Briefing Report" in html
        assert "<script>" not in html.lower()

        # Verify RunLog rows created in DB for all 4 stages
        run_logs = list(db_session.scalars(select(RunLog).where(RunLog.run_id == run_id)).all())
        assert len(run_logs) == 4
        combined_logs = "\n".join(r.message for r in run_logs)
        assert "[Step 1]" in combined_logs
        assert "[Step 4]" in combined_logs

        # Verify 4 pending OutboundApproval rows (2 calendar_schedule + 2 prospect_email)
        approvals = list(
            db_session.scalars(
                select(OutboundApproval).where(OutboundApproval.run_id == run_id)
            ).all()
        )
        assert len(approvals) == 4
        assert sum(a.action_type == "calendar_schedule" for a in approvals) == 2
        assert sum(a.action_type == "prospect_email" for a in approvals) == 2
        assert all(a.status == "pending_approval" for a in approvals)

        # Verify IdempotencyKey persisted for briefing delivery
        idem = db_session.get(IdempotencyKey, f"briefing:{run_id}")
        assert idem is not None

        # Re-executing the same run_id MUST NOT send a duplicate briefing email
        replay_res = await main_mod.run_live_adk_pipeline(
            sdr_id="sdr_001",
            csv_path=str(sample_leads_csv),
            top_n=2,
            output_path="briefing_e2e.html",
            recipient_email="somchai@example.com",
            run_id=run_id,
            search_mode="mock",
            integration_mode="mock",
            dry_run=False,
            auto_send_briefing=True,
            use_mcp=False,
            db_session=db_session,
            artifact_store=store,
            research_agent_override=ReplayResearchAgent(),
            writer_agent_override=ReplayWriterAgent(after_agent_callback=writer_guardrail_callback),
        )
        assert replay_res["briefing_sent"] is True
        assert spy_send.call_count == 1


def test_pipeline_telemetry_exact_latency_partial_chunk_guard_and_budgets() -> None:
    """
    Verify PipelineTelemetry:
    - Accurate monotonic per-agent wall-clock latency
    - Streaming partial chunks (`partial=True`) are ignored completely
    - BudgetExceededError aborts on both `max_llm_calls` and `max_run_cost_usd`
    - `finish_all_spans` cleans up open spans cleanly on errors.
    """
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    telemetry = PipelineTelemetry(
        run_id="tel_001",
        sdr_id="sdr_001",
        model_name="gemini-3.5-flash-lite",
        max_llm_calls=2,
        max_run_cost_usd=0.05,
        settings=settings,
    )

    cb_ctx = MagicMock(agent_name="research_agent")
    telemetry.before_agent_callback(cb_ctx)
    time.sleep(0.015)

    # Streaming partial chunk MUST be ignored
    partial_resp = MagicMock()
    partial_resp.partial = True
    partial_resp.usage_metadata = MagicMock(
        prompt_token_count=9999, candidates_token_count=9999, total_token_count=19998
    )
    telemetry.after_model_callback(cb_ctx, partial_resp)
    assert telemetry.llm_calls == 0
    assert telemetry.prompt_tokens == 0
    assert telemetry.estimated_cost_usd == 0.0

    # Non-partial response increments counters accurately
    req = MagicMock(model="gemini-3.5-flash-lite")
    telemetry.before_model_callback(cb_ctx, req)
    final_resp = MagicMock()
    final_resp.partial = False
    final_resp.model_version = "gemini-3.5-flash-lite"
    final_resp.usage_metadata = MagicMock(
        prompt_token_count=1000, candidates_token_count=400, total_token_count=1400
    )
    telemetry.after_model_callback(cb_ctx, final_resp)
    telemetry.after_agent_callback(cb_ctx)

    assert telemetry.llm_calls == 1
    assert telemetry.prompt_tokens == 1000
    assert telemetry.candidates_tokens == 400
    assert telemetry.total_tokens == 1400
    assert telemetry.estimated_cost_usd == settings.estimate_cost_usd(
        "gemini-3.5-flash-lite", 1000, 400
    )
    assert telemetry.agent_latencies_seconds["research_agent"] >= 0.01
    assert telemetry.total_latency_seconds >= 0.01

    metrics = telemetry.to_run_metrics()
    assert metrics.run_id == "tel_001"
    assert metrics.total_tokens == 1400

    # Exceeding max_llm_calls raises BudgetExceededError
    telemetry.before_model_callback(cb_ctx, req)
    telemetry.after_model_callback(cb_ctx, final_resp)
    assert telemetry.llm_calls == 2
    with pytest.raises(BudgetExceededError, match="LLM call budget exceeded"):
        telemetry.before_model_callback(cb_ctx, req)

    # Exceeding max_run_cost_usd raises BudgetExceededError
    tight_tel = PipelineTelemetry(
        run_id="tel_cost",
        sdr_id="sdr_001",
        model_name="gemini-3.6-flash",
        max_llm_calls=10,
        max_run_cost_usd=0.001,
        settings=settings,
    )
    tight_ctx = MagicMock(agent_name="writer_agent")
    tight_tel.before_agent_callback(tight_ctx)
    expensive_resp = MagicMock()
    expensive_resp.partial = False
    expensive_resp.model_version = "gemini-3.6-flash"
    expensive_resp.usage_metadata = MagicMock(
        prompt_token_count=200_000,
        candidates_token_count=50_000,
        total_token_count=250_000,
    )
    with pytest.raises(BudgetExceededError, match="Run cost budget exceeded"):
        tight_tel.after_model_callback(tight_ctx, expensive_resp)

    # finish_all_spans closes open spans cleanly without raising
    tight_tel.finish_all_spans(error=BudgetExceededError("aborted"))
    assert tight_tel._active_spans == {}

    # safe_state_dict handles None, JSON strings, malformed JSON, and plain dicts
    assert safe_state_dict(None, "x") is None
    assert safe_state_dict({"a": '{"k": 1}'}, "a") == {"k": 1}
    assert safe_state_dict({"a": "{broken"}, "a") == "{broken"


@pytest.mark.asyncio
async def test_run_live_adk_pipeline_missing_api_key_and_timeout(
    sample_leads_csv: Path, tmp_path: Path
) -> None:
    """Verify run_live_adk_pipeline fails fast without API key and enforces pipeline timeout."""
    with pytest.raises(RuntimeError, match="GOOGLE_API_KEY is not configured"):
        await main_mod.run_live_adk_pipeline(
            sdr_id="sdr_001",
            csv_path=str(sample_leads_csv),
            top_n=1,
            output_path=str(tmp_path / "out.html"),
            recipient_email="somchai@example.com",
            allowed_output_dir=tmp_path,
        )

    class _SlowAgent(ReplayResearchAgent):
        async def _run_async_impl(self, ctx: Any):
            await asyncio.sleep(2.0)
            if False:  # pragma: no cover
                yield

    with pytest.raises(TimeoutError, match="exceeded timeout"):
        await main_mod.run_live_adk_pipeline(
            sdr_id="sdr_001",
            csv_path=str(sample_leads_csv),
            top_n=1,
            output_path=str(tmp_path / "timeout.html"),
            recipient_email="somchai@example.com",
            allowed_output_dir=tmp_path,
            research_agent_override=_SlowAgent(),
            writer_agent_override=ReplayWriterAgent(),
            timeout_seconds=0.05,
        )
