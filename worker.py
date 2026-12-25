"""
DealPilot Standalone Background Worker Process.
Claims queued `PipelineRun` jobs atomically via `PostgresJobQueue`, lazily invokes
`main.run_pipeline_job`, persists final status & redacted logs, and handles graceful shutdown.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import inspect
import json
import signal
import threading
from typing import Any

from db.models import PipelineRun, utcnow
from db.session import append_run_log, init_db, session_scope
from models.schemas import PipelineRunStatus
from services.job_queue import PostgresJobQueue
from utils.logging import (
    clear_log_context,
    log_error,
    log_info,
    mask_pii,
    set_log_context,
)


def _execute_pipeline_job(run_id: str, params: dict[str, Any], *, db_session: Any) -> Any:
    """Lazily import and execute `main.run_pipeline_job`, handling sync or async returns."""
    main_module = importlib.import_module("main")
    run_pipeline_job = getattr(main_module, "run_pipeline_job", None)
    if not callable(run_pipeline_job):
        raise RuntimeError("main.run_pipeline_job is not available in the main module.")

    result = run_pipeline_job(run_id, params, db_session=db_session)
    if inspect.iscoroutine(result):
        return asyncio.run(result)
    return result


def process_one_job(database_url: str | None = None) -> bool:
    """
    Claim and execute a single queued `PipelineRun` job.
    Returns `True` if a job was claimed and processed, or `False` if the queue was empty.
    """
    queue = PostgresJobQueue()
    run_id: str | None = None
    sdr_id: str = ""
    params: dict[str, Any] = {}
    trace_id: str | None = None

    with session_scope(database_url) as claim_session:
        claimed = queue.claim_next_job(claim_session)
        if claimed is None:
            return False
        run_id = claimed.run_id
        sdr_id = claimed.sdr_id
        trace_id = claimed.trace_id
        try:
            loaded_params = json.loads(claimed.params_json or "{}")
            params = loaded_params if isinstance(loaded_params, dict) else {}
        except ValueError:
            params = {}
        params.setdefault("sdr_id", sdr_id)

    set_log_context(
        run_id=run_id,
        trace_id=trace_id,
        service="dealpilot-worker",
    )
    log_info("Worker claimed pipeline run %s for sdr_id=%s.", run_id, sdr_id)

    try:
        with session_scope(database_url) as exec_session:
            append_run_log(
                exec_session,
                run_id,
                "INFO",
                f"Worker started execution for sdr_id={sdr_id}.",
            )
            result = _execute_pipeline_job(run_id, params, db_session=exec_session)

            run = exec_session.get(PipelineRun, run_id)
            if run is not None:
                if isinstance(result, dict):
                    if not run.briefing_artifact_uri and result.get("briefing_artifact_uri"):
                        run.briefing_artifact_uri = str(result["briefing_artifact_uri"])
                    elif not run.briefing_artifact_uri and result.get("briefing_html_path"):
                        run.briefing_artifact_uri = str(result["briefing_html_path"])

                    if not run.metrics_json and result.get("metrics") is not None:
                        run.metrics_json = json.dumps(
                            result["metrics"], ensure_ascii=False, default=str
                        )
                    if not run.prompt_hashes_json and result.get("prompt_hashes") is not None:
                        run.prompt_hashes_json = json.dumps(
                            result["prompt_hashes"], ensure_ascii=False, default=str
                        )

                    if run.status == PipelineRunStatus.RUNNING.value:
                        pending_ids = result.get("pending_approval_ids") or []
                        run.status = (
                            PipelineRunStatus.PENDING_APPROVAL.value
                            if pending_ids
                            else PipelineRunStatus.COMPLETED.value
                        )
                elif run.status == PipelineRunStatus.RUNNING.value:
                    run.status = PipelineRunStatus.COMPLETED.value

                if run.finished_at is None:
                    run.finished_at = utcnow()

                append_run_log(
                    exec_session,
                    run_id,
                    "INFO",
                    f"Worker finished execution with status={run.status}.",
                )
        return True
    except Exception as exc:
        redacted_error = mask_pii(str(exc))
        log_error("Pipeline run %s failed in worker: %s", run_id, redacted_error)
        with session_scope(database_url) as err_session:
            failed_run = err_session.get(PipelineRun, run_id)
            if failed_run is not None:
                failed_run.status = PipelineRunStatus.FAILED.value
                failed_run.error_message = redacted_error
                failed_run.finished_at = utcnow()
            append_run_log(
                err_session,
                run_id,
                "ERROR",
                f"Pipeline execution failed: {redacted_error}",
            )
        return True
    finally:
        clear_log_context()


def run_worker_loop(
    poll_interval: float = 1.0,
    database_url: str | None = None,
    *,
    max_iterations: int | None = None,
) -> None:
    """
    Continuously poll for queued pipeline jobs until interrupted via SIGINT/SIGTERM
    or until `max_iterations` is reached.
    """
    if poll_interval <= 0:
        raise ValueError("poll_interval must be > 0.")

    init_db(database_url)
    stop_event = threading.Event()

    def _handle_shutdown(signum: int, _frame: Any) -> None:
        log_info("Received signal %d; stopping DealPilot worker gracefully.", signum)
        stop_event.set()

    installed_signals: list[tuple[int, Any]] = []
    if threading.current_thread() is threading.main_thread():
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    prev = signal.getsignal(sig)
                    signal.signal(sig, _handle_shutdown)
                    installed_signals.append((sig, prev))
                except (OSError, ValueError):
                    pass

    log_info("DealPilot worker started (poll_interval=%.2fs).", poll_interval)
    iterations = 0
    try:
        while not stop_event.is_set():
            worked = process_one_job(database_url=database_url)
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                break
            if not worked:
                stop_event.wait(timeout=poll_interval)
    finally:
        for sig, prev in installed_signals:
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass
        log_info("DealPilot worker stopped.")


def main() -> None:
    """CLI entrypoint for `dealpilot-worker`."""
    parser = argparse.ArgumentParser(description="Run the DealPilot background pipeline worker.")
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.0,
        help="Seconds to sleep between queue polls when idle (default: 1.0).",
    )
    parser.add_argument(
        "--database-url",
        type=str,
        default=None,
        help="Optional database URL override (defaults to DATABASE_URL setting).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process at most one queued job and exit.",
    )
    args = parser.parse_args()

    init_db(args.database_url)
    if args.once:
        process_one_job(database_url=args.database_url)
    else:
        run_worker_loop(
            poll_interval=args.poll_interval,
            database_url=args.database_url,
        )


__all__ = [
    "main",
    "process_one_job",
    "run_worker_loop",
]

if __name__ == "__main__":
    main()
