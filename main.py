"""
DealPilot Production CLI & Job Execution Entry Point.
Executes the 4-stage Hybrid Deterministic ADK SequentialAgent pipeline
(DeterministicCRM -> Research -> Writer -> DeterministicBriefing) with:
- UUID run IDs & OpenTelemetry / monotonic per-agent telemetry
- Runtime timeout (`pipeline_timeout_seconds`) and LLM call/cost budgets
- Zero global `os.environ` mutations
- Strict Pydantic validation across all 4 stages
- Redacted `--metrics-out` exports (never writing raw prospect PII to disk)
- Graceful SIGINT/SIGTERM cancellation and MCP toolset teardown
- Reusable `run_pipeline_job` entrypoint for `worker.py` and Cloud Tasks
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
import threading
import uuid
from collections.abc import Coroutine
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from google.adk.runners import RunConfig, Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import ValidationError

from agents.callbacks import PipelineTelemetry, safe_state_dict
from agents.orchestrator import create_orchestrator
from agents.writer_agent import load_sdr_style
from config import PROJECT_ROOT, get_settings
from mcp_servers.factory import close_toolsets, resolve_data_path
from models.schemas import (
    CRMAgentOutput,
    PipelineRunStatus,
    ResearchAgentOutput,
    RunMetrics,
    SchedulerAgentOutput,
    WriterAgentOutput,
)
from security.paths import validate_identifier
from security.policies import assert_briefing_recipient_allowed
from utils.logging import (
    clear_log_context,
    log_error,
    log_info,
    log_warning,
    mask_pii,
    set_log_context,
)

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError, ValueError) as exc:
        log_warning("Could not reconfigure stdout to UTF-8: %s", exc)


STEP_LABELS: dict[str, str] = {
    "crm_agent": "[Step 1] Ranking CRM leads via Deterministic CRM Stage...",
    "research_agent": "[Step 2] Researching prospect companies via Research Agent...",
    "writer_agent": "[Step 3] Drafting persona-matched outreach emails via Writer Agent...",
    "scheduler_agent": "[Step 4] Generating Daily Briefing & queuing HITL approvals via Deterministic Briefing Stage...",
}


def _safe_print(msg: str) -> None:
    print(mask_pii(msg), flush=True)


def _validate_all_stage_outputs(
    final_state: dict[str, Any],
) -> tuple[
    CRMAgentOutput,
    ResearchAgentOutput,
    WriterAgentOutput,
    SchedulerAgentOutput,
]:
    """Validate all 4 stage outputs against their canonical Pydantic v2 schemas."""
    ranked_raw = safe_state_dict(final_state, "ranked_leads")
    research_raw = safe_state_dict(final_state, "company_research")
    drafts_raw = safe_state_dict(final_state, "email_drafts")
    scheduler_raw = safe_state_dict(final_state, "scheduler_result")

    missing = [
        name
        for name, val in (
            ("ranked_leads", ranked_raw),
            ("company_research", research_raw),
            ("email_drafts", drafts_raw),
            ("scheduler_result", scheduler_raw),
        )
        if val is None
    ]
    if missing:
        raise RuntimeError(f"Pipeline completed with missing stage output(s): {', '.join(missing)}")

    try:
        crm_out = CRMAgentOutput.model_validate(ranked_raw)
        research_out = ResearchAgentOutput.model_validate(research_raw)
        writer_out = WriterAgentOutput.model_validate(drafts_raw)
        scheduler_out = SchedulerAgentOutput.model_validate(scheduler_raw)
    except ValidationError as exc:
        raise RuntimeError(
            f"Pipeline stage output failed Pydantic schema validation: {exc}"
        ) from exc

    return crm_out, research_out, writer_out, scheduler_out


def build_redacted_metrics_export(result: dict[str, Any]) -> dict[str, Any]:
    """
    Construct a PII-free JSON payload for `--metrics-out` containing ONLY
    validated `RunMetrics` and aggregate stage status counts.
    Never includes prospect emails, contact names, CRM notes, or email bodies.
    """
    metrics_raw = result.get("metrics") or {}
    run_metrics = RunMetrics.model_validate(metrics_raw)
    stage_counts = dict(result.get("stage_counts") or {})
    return {
        "run_id": run_metrics.run_id,
        "status": result.get("status", PipelineRunStatus.COMPLETED.value),
        "sdr_id": run_metrics.sdr_id,
        "model": result.get("model", ""),
        "dry_run": bool(result.get("dry_run", False)),
        "use_mcp": bool(result.get("use_mcp", False)),
        "stage_schema_valid": bool(result.get("stage_schema_valid", True)),
        "stage_counts": stage_counts,
        "briefing_sent": bool(result.get("briefing_sent", False)),
        "briefing_mode": str(result.get("briefing_mode", "mock")),
        "pending_approvals_count": len(result.get("pending_approval_ids") or []),
        "guardrail_warnings_count": len(result.get("guardrail_warnings") or []),
        "metrics": run_metrics.model_dump(mode="json"),
        "timestamp": result.get("timestamp", datetime.now(UTC).isoformat()),
    }


async def run_live_adk_pipeline(
    sdr_id: str,
    csv_path: str | None,
    top_n: int,
    output_path: str,
    recipient_email: str,
    model: str | None = None,
    *,
    run_id: str | None = None,
    search_mode: str | None = None,
    integration_mode: str | None = None,
    dry_run: bool = False,
    auto_send_briefing: bool | None = None,
    use_mcp: bool = False,
    crm_backend: str | None = None,
    allowed_output_dir: Path | None = None,
    db_session: Any = None,
    crm_repository: Any = None,
    artifact_store: Any = None,
    research_agent_override: Any = None,
    writer_agent_override: Any = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """
    Execute the 4-stage Hybrid Deterministic ADK SequentialAgent pipeline
    with runtime budget guards, timeout enforcement, telemetry callbacks,
    and guaranteed MCP toolset cleanup.
    """
    settings = get_settings()
    resolved_run_id = (run_id or uuid.uuid4().hex).strip()
    resolved_sdr_id = validate_identifier(sdr_id, field_name="sdr_id")

    if isinstance(top_n, bool) or int(top_n) < 1:
        raise ValueError(f"top_n must be >= 1 (got {top_n!r}).")
    resolved_top_n = int(top_n)

    validated_recipient = assert_briefing_recipient_allowed(
        recipient_email,
        settings.allowed_briefing_domains,
        app_env=settings.app_env,
    )

    if artifact_store is None and settings.artifact_backend != "gcs":
        resolved_output = str(
            resolve_data_path(
                output_path,
                allowed_dir=allowed_output_dir or (PROJECT_ROOT / "data"),
                allowed_suffixes=(".html",),
            )
        )
    else:
        resolved_output = output_path

    resolved_model = (model or settings.adk_model).strip()
    resolved_search_mode = (search_mode or settings.search_mode).strip().lower()
    resolved_integration_mode = (integration_mode or settings.integration_mode).strip().lower()
    resolved_auto_send = (
        settings.auto_send_briefing if auto_send_briefing is None else bool(auto_send_briefing)
    )
    resolved_timeout = (
        float(timeout_seconds)
        if timeout_seconds is not None
        else float(settings.pipeline_timeout_seconds)
    )

    using_all_overrides = research_agent_override is not None and writer_agent_override is not None
    if not using_all_overrides:
        has_api_key = bool(settings.google_api_key_value)
        if not has_api_key and not settings.google_genai_use_vertexai:
            raise RuntimeError(
                "GOOGLE_API_KEY is not configured (and GOOGLE_GENAI_USE_VERTEXAI=false). "
                "Set GOOGLE_API_KEY in .env / Secret Manager or run scripts/demo_pipeline.py."
            )

    sdr_profile = load_sdr_style(resolved_sdr_id)

    telemetry = PipelineTelemetry(
        run_id=resolved_run_id,
        sdr_id=resolved_sdr_id,
        model_name=resolved_model,
        max_llm_calls=settings.max_llm_calls,
        max_run_cost_usd=settings.max_run_cost_usd,
        settings=settings,
    )

    mcp_env_overrides: dict[str, str] = {
        "SEARCH_MODE": resolved_search_mode,
        "INTEGRATION_MODE": resolved_integration_mode,
    }

    pipeline, toolsets = create_orchestrator(
        model=resolved_model if model is not None else None,
        use_mcp=use_mcp,
        telemetry=telemetry,
        db_session=db_session,
        crm_repository=crm_repository,
        artifact_store=artifact_store,
        research_agent_override=research_agent_override,
        writer_agent_override=writer_agent_override,
        mcp_env_overrides=mcp_env_overrides,
    )

    session_service = InMemorySessionService()
    initial_state: dict[str, Any] = {
        "run_id": resolved_run_id,
        "top_n": resolved_top_n,
        "sdr_id": resolved_sdr_id,
        "sdr_profile": sdr_profile,
        "recipient_email": validated_recipient,
        "output_path": resolved_output,
        "search_mode": resolved_search_mode,
        "integration_mode": resolved_integration_mode,
        "dry_run": bool(dry_run),
        "auto_send_briefing": resolved_auto_send,
    }
    if csv_path is not None and str(csv_path).strip():
        initial_state["csv_path"] = str(csv_path)
    if crm_backend is not None and str(crm_backend).strip():
        initial_state["crm_backend"] = str(crm_backend).strip().lower()
    if allowed_output_dir is not None:
        initial_state["allowed_output_dir"] = str(allowed_output_dir)

    session_id = f"dealpilot_{resolved_run_id}"
    await session_service.create_session(
        app_name="dealpilot_orchestrator",
        user_id=resolved_sdr_id,
        session_id=session_id,
        state=initial_state,
    )

    runner = Runner(
        agent=pipeline,
        session_service=session_service,
        app_name="dealpilot_orchestrator",
    )

    user_message = types.Content(
        role="user",
        parts=[
            types.Part(
                text=(
                    f"Run the DealPilot Daily Sales Briefing pipeline "
                    f"(run_id={resolved_run_id}, sdr={resolved_sdr_id}, top_n={resolved_top_n}, "
                    f"dry_run={dry_run})."
                )
            )
        ],
    )
    run_config = RunConfig(max_llm_calls=settings.max_llm_calls)

    set_log_context(run_id=resolved_run_id)
    log_info(
        "Starting DealPilot Hybrid Deterministic Pipeline "
        "(run_id=%s, model=%s, sdr=%s, use_mcp=%s, dry_run=%s).",
        resolved_run_id,
        resolved_model,
        resolved_sdr_id,
        use_mcp,
        dry_run,
    )
    _safe_print(
        f"Starting DealPilot Pipeline (run_id={resolved_run_id}, model={resolved_model}, "
        f"sdr={resolved_sdr_id}, use_mcp={use_mcp}, dry_run={dry_run})"
    )

    seen_agents: set[str] = set()

    async def _drive_runner() -> None:
        async for event in runner.run_async(
            user_id=resolved_sdr_id,
            session_id=session_id,
            new_message=user_message,
            run_config=run_config,
        ):
            author = getattr(event, "author", None)
            if author in STEP_LABELS and author not in seen_agents:
                seen_agents.add(author)
                _safe_print(STEP_LABELS[author])
                if db_session is not None:
                    try:
                        from db.session import append_run_log

                        append_run_log(db_session, resolved_run_id, "INFO", STEP_LABELS[author])
                    except Exception as exc:
                        log_warning("Failed to append DB stage log: %s", exc)

            if hasattr(event, "get_function_calls") and author:
                for fc in event.get_function_calls() or []:
                    fc_name = getattr(fc, "name", "")
                    if fc_name and fc_name != "set_model_response" and use_mcp:
                        telemetry.record_tool_call(str(author), str(fc_name))

    run_error: BaseException | None = None
    try:
        await asyncio.wait_for(_drive_runner(), timeout=resolved_timeout)
    except TimeoutError as exc:
        run_error = exc
        raise TimeoutError(
            f"DealPilot pipeline exceeded timeout of {resolved_timeout:.1f}s "
            f"(run_id={resolved_run_id})."
        ) from exc
    except BaseException as exc:
        run_error = exc
        raise
    finally:
        telemetry.finish_all_spans(error=run_error)
        await close_toolsets(toolsets)
        clear_log_context()

    final_session = await session_service.get_session(
        app_name="dealpilot_orchestrator",
        user_id=resolved_sdr_id,
        session_id=session_id,
    )
    final_state = dict(final_session.state) if final_session and final_session.state else {}

    crm_out, research_out, writer_out, scheduler_out = _validate_all_stage_outputs(final_state)

    run_metrics = telemetry.to_run_metrics()
    telemetry_summary = telemetry.to_summary_dict()
    pending_ids = list(scheduler_out.pending_approval_ids)
    final_status = (
        PipelineRunStatus.PENDING_APPROVAL.value
        if pending_ids
        else PipelineRunStatus.COMPLETED.value
    )

    stage_counts = {
        "ranked_leads": len(crm_out.ranked_leads),
        "companies_researched": len(research_out.research_results),
        "email_drafts": len(writer_out.drafts),
        "scheduled_events": len(scheduler_out.scheduled_events),
        "pending_approvals": len(pending_ids),
    }

    return {
        "run_id": resolved_run_id,
        "status": final_status,
        "mode": "dry_run" if dry_run else "live",
        "model": resolved_model,
        "sdr_id": resolved_sdr_id,
        "sdr_profile": sdr_profile,
        "dry_run": bool(dry_run),
        "use_mcp": bool(use_mcp),
        "stage_schema_valid": True,
        "stage_counts": stage_counts,
        "ranked_leads": crm_out.model_dump(mode="json"),
        "company_research": research_out.model_dump(mode="json"),
        "email_drafts": writer_out.model_dump(mode="json"),
        "scheduler_result": scheduler_out.model_dump(mode="json"),
        "output_path": scheduler_out.briefing_html_path,
        "briefing_html_path": scheduler_out.briefing_html_path,
        "briefing_artifact_uri": scheduler_out.briefing_html_path,
        "briefing_sent": scheduler_out.briefing_sent,
        "briefing_mode": scheduler_out.briefing_mode,
        "pending_approval_ids": pending_ids,
        "recipient_email": scheduler_out.briefing_recipient,
        "prompt_hashes": dict(telemetry.prompt_hashes),
        "guardrail_warnings": list(telemetry.guardrail_warnings),
        "metrics": run_metrics.model_dump(mode="json"),
        "telemetry": telemetry_summary,
        "timestamp": datetime.now(UTC).isoformat(),
    }


async def run_pipeline_job(
    run_id: str,
    params: dict[str, Any],
    *,
    db_session: Any = None,
    crm_repository: Any = None,
    artifact_store: Any = None,
    research_agent_override: Any = None,
    writer_agent_override: Any = None,
) -> dict[str, Any]:
    """
    Durable background job executor invoked by `worker.py` and Cloud Tasks
    `/internal/tasks/execute`. Updates `PipelineRun` and `RunLog` rows when
    `db_session` is supplied and returns validated outputs + redacted telemetry.
    """
    settings = get_settings()
    resolved_run_id = (run_id or uuid.uuid4().hex).strip()
    job_params = dict(params or {})

    sdr_id = str(job_params.get("sdr_id") or settings.default_sdr_id)
    raw_top_n = job_params.get("top_n", settings.default_top_n)
    if isinstance(raw_top_n, bool):
        raise ValueError(f"top_n must be an integer >= 1 (got {raw_top_n!r}).")
    top_n = int(raw_top_n)
    csv_path = job_params.get("csv_path")
    output_path = str(
        job_params.get("output_path")
        or f"data/briefing_{sdr_id.replace('_', '')}_{resolved_run_id[:8]}.html"
    )
    recipient_email = str(job_params.get("recipient_email") or settings.briefing_recipient_email)
    model = job_params.get("model")
    search_mode = job_params.get("search_mode")
    integration_mode = job_params.get("integration_mode")
    dry_run = bool(job_params.get("dry_run", False))
    auto_send_briefing = job_params.get("auto_send_briefing")
    use_mcp = bool(job_params.get("use_mcp", False))
    crm_backend = job_params.get("crm_backend")
    timeout_seconds = job_params.get("timeout_seconds")
    raw_allowed_dir = job_params.get("allowed_output_dir")
    allowed_output_dir = Path(str(raw_allowed_dir)) if raw_allowed_dir else None

    run_record: Any = None
    if db_session is not None:
        from db.models import PipelineRun, utcnow
        from db.session import append_run_log

        run_record = db_session.get(PipelineRun, resolved_run_id)
        if run_record is not None:
            run_record.status = PipelineRunStatus.RUNNING.value
            if run_record.started_at is None:
                run_record.started_at = utcnow()
            db_session.flush()
        append_run_log(
            db_session,
            resolved_run_id,
            "INFO",
            f"Starting pipeline job (sdr_id={sdr_id}, top_n={top_n}, dry_run={dry_run}).",
        )

    try:
        result = await run_live_adk_pipeline(
            sdr_id=sdr_id,
            csv_path=str(csv_path) if csv_path else None,
            top_n=top_n,
            output_path=output_path,
            recipient_email=recipient_email,
            model=str(model) if model else None,
            run_id=resolved_run_id,
            search_mode=str(search_mode) if search_mode else None,
            integration_mode=str(integration_mode) if integration_mode else None,
            dry_run=dry_run,
            auto_send_briefing=auto_send_briefing,
            use_mcp=use_mcp,
            crm_backend=str(crm_backend) if crm_backend else None,
            allowed_output_dir=allowed_output_dir,
            db_session=db_session,
            crm_repository=crm_repository,
            artifact_store=artifact_store,
            research_agent_override=research_agent_override,
            writer_agent_override=writer_agent_override,
            timeout_seconds=float(timeout_seconds) if timeout_seconds is not None else None,
        )
    except asyncio.CancelledError:
        if db_session is not None:
            from db.models import utcnow
            from db.session import append_run_log

            if run_record is not None:
                run_record.status = PipelineRunStatus.CANCELLED.value
                run_record.finished_at = utcnow()
                db_session.flush()
            append_run_log(
                db_session,
                resolved_run_id,
                "WARNING",
                "Pipeline job was cancelled.",
            )
        raise
    except Exception as exc:
        redacted_err = mask_pii(str(exc))
        if db_session is not None:
            from db.models import utcnow
            from db.session import append_run_log

            if run_record is not None:
                run_record.status = PipelineRunStatus.FAILED.value
                run_record.error_message = redacted_err
                run_record.finished_at = utcnow()
                db_session.flush()
            append_run_log(
                db_session,
                resolved_run_id,
                "ERROR",
                f"Pipeline job failed: {redacted_err}",
            )
        raise

    if db_session is not None:
        from db.models import utcnow
        from db.session import append_run_log

        if run_record is not None:
            run_record.status = str(result["status"])
            run_record.briefing_artifact_uri = str(result["briefing_artifact_uri"])
            run_record.metrics_json = json.dumps(result["metrics"], ensure_ascii=False, default=str)
            run_record.prompt_hashes_json = json.dumps(
                result["prompt_hashes"], ensure_ascii=False, default=str
            )
            trace_id = (result.get("telemetry") or {}).get("trace_id")
            if trace_id and not run_record.trace_id:
                run_record.trace_id = str(trace_id)
            run_record.finished_at = utcnow()
            db_session.flush()
        append_run_log(
            db_session,
            resolved_run_id,
            "INFO",
            f"Pipeline job completed with status={result['status']} "
            f"(approvals={len(result['pending_approval_ids'])}, "
            f"briefing_mode={result['briefing_mode']}).",
        )

    return result


async def _run_with_signal_handling(coro: Coroutine[Any, Any, dict[str, Any]]) -> dict[str, Any]:
    """
    Run an async pipeline coroutine with SIGINT/SIGTERM handlers that cleanly cancel
    the active task so `finally` blocks close MCP toolsets and flush telemetry spans.
    """
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(coro)
    installed_posix: list[int] = []
    installed_win: list[tuple[int, Any]] = []

    def _request_cancel(sig_name: str) -> None:
        log_warning("Received %s; cancelling DealPilot pipeline cleanly...", sig_name)
        if not task.done():
            task.cancel()

    is_main_thread = threading.current_thread() is threading.main_thread()
    if is_main_thread:
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                loop.add_signal_handler(sig, _request_cancel, sig_name)
                installed_posix.append(sig)
            except (NotImplementedError, RuntimeError, OSError, ValueError):
                try:
                    prev = signal.getsignal(sig)

                    def _sync_handler(_signum: int, _frame: Any, _name: str = sig_name) -> None:
                        loop.call_soon_threadsafe(_request_cancel, _name)

                    signal.signal(sig, _sync_handler)
                    installed_win.append((sig, prev))
                except (OSError, ValueError):
                    pass

    try:
        return await task
    finally:
        for sig in installed_posix:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError, OSError, ValueError):
                pass
        for sig, prev in installed_win:
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    settings = get_settings()
    parser = argparse.ArgumentParser(
        description="DealPilot Production Sales Briefing CLI (Hybrid Deterministic ADK Pipeline)"
    )
    parser.add_argument(
        "--sdr-id",
        type=str,
        default=settings.default_sdr_id,
        help="SDR persona ID (e.g., sdr_001 = Somchai, sdr_002 = Kevin)",
    )
    parser.add_argument(
        "--csv",
        type=str,
        default=settings.crm_csv_path,
        help="Path to CRM CSV data file (contained within data/)",
    )
    parser.add_argument(
        "--top-n",
        type=int,
        default=settings.default_top_n,
        help="Number of top prioritized leads to process (must be >= 1)",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=settings.briefing_output_path,
        help="Destination path for generated HTML briefing report (contained within data/)",
    )
    parser.add_argument(
        "--recipient-email",
        type=str,
        default=settings.briefing_recipient_email,
        help="Recipient email address for Daily Briefing delivery",
    )
    parser.add_argument(
        "--search-mode",
        choices=["auto", "live", "mock"],
        default=settings.search_mode,
        help="Web search mode override passed via session state (no env mutation)",
    )
    parser.add_argument(
        "--integration-mode",
        choices=["auto", "live", "mock"],
        default=settings.integration_mode,
        help="Google integration mode override passed via session state (no env mutation)",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=settings.adk_model,
        help="Override Gemini model name (defaults to config.ADK_MODEL)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate pipeline and render briefing without sending outbound emails or mutating external systems",
    )
    parser.add_argument(
        "--use-mcp",
        action="store_true",
        help="Wire Research Agent via the pruned Web Search FastMCP stdio server instead of in-process cached async tool",
    )
    parser.add_argument(
        "--no-send-briefing",
        action="store_true",
        help="Generate HTML briefing artifact without emailing the Daily Briefing to the SDR",
    )
    parser.add_argument(
        "--metrics-out",
        type=str,
        default="",
        help="Optional path to save redacted JSON RunMetrics & stage counts (zero raw PII)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = get_settings()

    if args.top_n < 1:
        _safe_print(f"ERROR: --top-n must be >= 1 (got {args.top_n}).")
        return 2

    try:
        validate_identifier(args.sdr_id, field_name="sdr_id")
        load_sdr_style(args.sdr_id)
        assert_briefing_recipient_allowed(
            args.recipient_email,
            settings.allowed_briefing_domains,
            app_env=settings.app_env,
        )
        resolved_output = resolve_data_path(
            args.output,
            allowed_dir=PROJECT_ROOT / "data",
            allowed_suffixes=(".html",),
        )
        resolved_csv = resolve_data_path(
            args.csv,
            allowed_dir=PROJECT_ROOT / "data",
            allowed_suffixes=(".csv",),
        )
    except Exception as exc:
        _safe_print(f"ERROR: Invalid CLI arguments: {exc}")
        return 2

    if not resolved_csv.is_file():
        _safe_print(f"ERROR: CRM CSV file not found at {resolved_csv}")
        return 1

    run_id = uuid.uuid4().hex
    auto_send = False if args.no_send_briefing else settings.auto_send_briefing

    try:
        result = asyncio.run(
            _run_with_signal_handling(
                run_live_adk_pipeline(
                    sdr_id=args.sdr_id,
                    csv_path=str(resolved_csv),
                    top_n=args.top_n,
                    output_path=str(resolved_output),
                    recipient_email=args.recipient_email,
                    model=args.model,
                    run_id=run_id,
                    search_mode=args.search_mode,
                    integration_mode=args.integration_mode,
                    dry_run=args.dry_run,
                    auto_send_briefing=auto_send,
                    use_mcp=args.use_mcp,
                )
            )
        )
    except asyncio.CancelledError:
        _safe_print("Pipeline interrupted and cancelled cleanly.")
        return 130
    except KeyboardInterrupt:
        _safe_print("Pipeline interrupted by user.")
        return 130
    except Exception as exc:
        log_error("DealPilot CLI pipeline failed: %s", exc)
        _safe_print(f"ERROR: Pipeline failed: {exc}")
        return 1

    if args.metrics_out:
        redacted_export = build_redacted_metrics_export(result)
        metrics_path = Path(args.metrics_out)
        metrics_path.parent.mkdir(parents=True, exist_ok=True)
        metrics_path.write_text(
            json.dumps(redacted_export, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    sched = result.get("scheduler_result") or {}
    telemetry = result.get("telemetry") or {}
    _safe_print("=" * 72)
    _safe_print(
        f"DealPilot Pipeline Complete | run_id={result.get('run_id')} | "
        f"mode={result.get('mode')} | "
        f"total_latency={telemetry.get('total_latency_ms')}ms | "
        f"briefing_mode={sched.get('briefing_mode')} | "
        f"html={sched.get('briefing_html_path', resolved_output)}"
    )
    _safe_print("=" * 72)
    return 0


__all__ = [
    "STEP_LABELS",
    "build_redacted_metrics_export",
    "main",
    "parse_args",
    "run_live_adk_pipeline",
    "run_pipeline_job",
]


if __name__ == "__main__":
    raise SystemExit(main())
