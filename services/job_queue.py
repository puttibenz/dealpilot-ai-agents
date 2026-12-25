"""
Durable Job Queue & Task Dispatchers for DealPilot Pipeline Executions.
Supports transactional PostgreSQL/SQLite polling (`PostgresJobQueue`) and
Google Cloud Tasks OIDC HTTP dispatch (`CloudTasksDispatcher`).
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Protocol, cast, runtime_checkable

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from config import Settings, get_settings
from db.models import PipelineRun, utcnow
from models.schemas import IntegrationError, PipelineRunStatus
from security.paths import validate_identifier
from services.approval_service import record_audit_event
from utils.logging import mask_pii


@runtime_checkable
class JobDispatcher(Protocol):
    """Canonical pipeline job dispatch contract."""

    def enqueue(
        self,
        session: Session,
        *,
        sdr_id: str,
        params: dict[str, Any],
        actor: str,
        trace_id: str | None = None,
    ) -> PipelineRun: ...


class PostgresJobQueue:
    """
    Database-backed durable job queue.
    Uses `FOR UPDATE SKIP LOCKED` on PostgreSQL and atomic conditional UPDATE fallback on SQLite.
    """

    def enqueue(
        self,
        session: Session,
        *,
        sdr_id: str,
        params: dict[str, Any],
        actor: str,
        trace_id: str | None = None,
    ) -> PipelineRun:
        clean_sdr_id = validate_identifier(sdr_id, field_name="sdr_id")
        run = PipelineRun(
            run_id=uuid.uuid4().hex,
            sdr_id=clean_sdr_id,
            status=PipelineRunStatus.QUEUED.value,
            params_json=json.dumps(params or {}, ensure_ascii=False, default=str),
            trace_id=trace_id,
        )
        session.add(run)
        session.flush()

        record_audit_event(
            session,
            actor=actor,
            sdr_id=clean_sdr_id,
            action="pipeline_run.enqueued",
            resource_type="pipeline_run",
            resource_id=run.run_id,
            metadata={"queue": "postgres", "trace_id": trace_id},
        )
        return run

    def claim_next_job(self, session: Session) -> PipelineRun | None:
        """
        Atomically claim the oldest `queued` pipeline run and transition it to `running`.
        Returns `None` when no queued work is available.
        """
        dialect_name = session.bind.dialect.name if session.bind is not None else "sqlite"
        stmt = (
            select(PipelineRun)
            .where(PipelineRun.status == PipelineRunStatus.QUEUED.value)
            .order_by(PipelineRun.created_at.asc(), PipelineRun.run_id.asc())
            .limit(1)
        )
        if dialect_name == "postgresql":
            stmt = stmt.with_for_update(skip_locked=True)

        candidate = session.scalars(stmt).first()
        if candidate is None:
            return None

        now = utcnow()
        result = cast(
            CursorResult[Any],
            session.execute(
                update(PipelineRun)
                .where(
                    PipelineRun.run_id == candidate.run_id,
                    PipelineRun.status == PipelineRunStatus.QUEUED.value,
                )
                .values(
                    status=PipelineRunStatus.RUNNING.value,
                    started_at=now,
                )
            ),
        )
        if (result.rowcount or 0) != 1:
            return None

        session.flush()
        session.refresh(candidate)
        return candidate

    def cancel_job(self, session: Session, run_id: str, actor: str) -> PipelineRun:
        """Cancel a queued or running pipeline job and record an audit event."""
        run = session.get(PipelineRun, run_id)
        if run is None:
            raise ValueError(f"PipelineRun '{run_id}' not found.")

        if run.status == PipelineRunStatus.CANCELLED.value:
            return run
        if run.status in {
            PipelineRunStatus.COMPLETED.value,
            PipelineRunStatus.FAILED.value,
        }:
            raise ValueError(
                f"Cannot cancel PipelineRun '{run_id}' in terminal status '{run.status}'."
            )

        previous_status = run.status
        run.status = PipelineRunStatus.CANCELLED.value
        run.finished_at = utcnow()
        session.flush()

        record_audit_event(
            session,
            actor=actor,
            sdr_id=run.sdr_id,
            action="pipeline_run.cancelled",
            resource_type="pipeline_run",
            resource_id=run.run_id,
            metadata={"previous_status": previous_status},
        )
        return run


class CloudTasksDispatcher:
    """
    Production job dispatcher that records a `PipelineRun(status='queued')` row
    and enqueues an OIDC-authenticated HTTP POST task in Google Cloud Tasks.
    """

    def __init__(
        self,
        *,
        queue_path: str,
        target_url: str,
        service_account_email: str,
        client: Any | None = None,
    ) -> None:
        self.queue_path = (queue_path or "").strip()
        self.target_url = (target_url or "").strip()
        self.service_account_email = (service_account_email or "").strip()
        if not self.queue_path:
            raise ValueError("CLOUD_TASKS_QUEUE_PATH must be configured.")
        if not self.target_url:
            raise ValueError("CLOUD_TASKS_TARGET_URL must be configured.")
        self._client = client

    def _get_client_and_method(self) -> tuple[Any, Any]:
        from google.cloud import tasks_v2

        client = self._client if self._client is not None else tasks_v2.CloudTasksClient()
        return client, tasks_v2.HttpMethod.POST

    def enqueue(
        self,
        session: Session,
        *,
        sdr_id: str,
        params: dict[str, Any],
        actor: str,
        trace_id: str | None = None,
    ) -> PipelineRun:
        clean_sdr_id = validate_identifier(sdr_id, field_name="sdr_id")
        run = PipelineRun(
            run_id=uuid.uuid4().hex,
            sdr_id=clean_sdr_id,
            status=PipelineRunStatus.QUEUED.value,
            params_json=json.dumps(params or {}, ensure_ascii=False, default=str),
            trace_id=trace_id,
        )
        session.add(run)
        session.flush()

        payload_bytes = json.dumps(
            {
                "run_id": run.run_id,
                "sdr_id": clean_sdr_id,
                "params": params or {},
                "trace_id": trace_id,
            },
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")

        try:
            client, post_method = self._get_client_and_method()
            http_request: dict[str, Any] = {
                "http_method": post_method,
                "url": self.target_url,
                "headers": {"Content-Type": "application/json"},
                "body": payload_bytes,
            }
            if self.service_account_email:
                http_request["oidc_token"] = {
                    "service_account_email": self.service_account_email,
                    "audience": self.target_url,
                }
            client.create_task(
                parent=self.queue_path,
                task={"http_request": http_request},
            )
        except Exception as exc:
            run.status = PipelineRunStatus.FAILED.value
            run.error_message = mask_pii(f"Cloud Tasks dispatch failed: {exc}")
            run.finished_at = utcnow()
            session.flush()
            raise IntegrationError(
                f"Failed to dispatch Cloud Task for run '{run.run_id}': {exc}"
            ) from exc

        record_audit_event(
            session,
            actor=actor,
            sdr_id=clean_sdr_id,
            action="pipeline_run.enqueued",
            resource_type="pipeline_run",
            resource_id=run.run_id,
            metadata={"queue": "cloud_tasks", "trace_id": trace_id},
        )
        return run


def get_job_dispatcher(settings: Settings | None = None) -> JobDispatcher:
    """Resolve the active JobDispatcher (`PostgresJobQueue` or `CloudTasksDispatcher`)."""
    resolved = settings or get_settings()
    if resolved.queue_backend == "cloud_tasks":
        return CloudTasksDispatcher(
            queue_path=resolved.cloud_tasks_queue_path,
            target_url=resolved.cloud_tasks_target_url,
            service_account_email=resolved.cloud_tasks_service_account,
        )
    return PostgresJobQueue()


__all__ = [
    "CloudTasksDispatcher",
    "JobDispatcher",
    "PostgresJobQueue",
    "get_job_dispatcher",
]
