"""
SQLAlchemy 2.0 ORM Models for DealPilot AI Agents.
Supports both PostgreSQL (psycopg) and SQLite (tests/local development).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.engine.interfaces import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def _new_uuid() -> str:
    return uuid.uuid4().hex


class UTCDateTime(TypeDecorator[datetime]):
    """
    Timezone-aware UTC DateTime column type that guarantees aware UTC datetimes
    across both PostgreSQL and SQLite (which otherwise returns naive datetimes).
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class Base(DeclarativeBase):
    """Canonical SQLAlchemy 2.0 Declarative Base for DealPilot."""


class SDRUser(Base):
    """Registered Sales Development Representative user and persona configuration."""

    __tablename__ = "sdr_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sdr_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(
        String(32), nullable=False, default="sdr", server_default="sdr"
    )
    timezone: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="Asia/Bangkok",
        server_default="Asia/Bangkok",
    )
    style_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=sa.true()
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)


class LeadRecord(Base):
    """Persistent CRM lead record stored in PostgreSQL/SQLite."""

    __tablename__ = "leads"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    crm_source: Mapped[str] = mapped_column(
        String(64), nullable=False, default="postgres", server_default="postgres"
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    company: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    email: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    deal_value: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    deal_stage: Mapped[str] = mapped_column(String(32), nullable=False)
    last_contact_date: Mapped[str] = mapped_column(String(10), nullable=False)
    do_not_contact: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.false()
    )
    timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, default="UTC", server_default="UTC"
    )
    locale: Mapped[str] = mapped_column(
        String(16), nullable=False, default="en", server_default="en"
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utcnow, onupdate=utcnow
    )


class SuppressionEntry(Base):
    """Global opt-out / do-not-contact email suppression list."""

    __tablename__ = "suppression_list"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    reason: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    source: Mapped[str] = mapped_column(
        String(64), nullable=False, default="manual", server_default="manual"
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)


class OAuthTokenRecord(Base):
    """Fernet-encrypted per-SDR OAuth credentials for Google Calendar and Gmail."""

    __tablename__ = "oauth_tokens"
    __table_args__ = (UniqueConstraint("sdr_id", "provider", name="uq_oauth_tokens_sdr_provider"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sdr_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    scopes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    encrypted_token_blob: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utcnow, onupdate=utcnow
    )


class CompanyResearchCache(Base):
    """TTL-cached company research dossiers to reduce latency and search quota spend."""

    __tablename__ = "company_research_cache"

    company_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    search_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, default="mock", server_default="mock"
    )
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True, nullable=False)


class PipelineRun(Base):
    """Durable job record tracking each DealPilot briefing pipeline execution."""

    __tablename__ = "pipeline_runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_new_uuid)
    sdr_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        index=True,
        nullable=False,
        default="queued",
        server_default="queued",
    )
    params_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    metrics_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    briefing_artifact_uri: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_hashes_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    logs: Mapped[list[RunLog]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    approvals: Mapped[list[OutboundApproval]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class RunLog(Base):
    """Redacted per-run operational log entries for UI streaming and diagnostics."""

    __tablename__ = "run_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("pipeline_runs.run_id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    level: Mapped[str] = mapped_column(
        String(16), nullable=False, default="INFO", server_default="INFO"
    )
    message: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)

    run: Mapped[PipelineRun] = relationship(back_populates="logs")


class OutboundApproval(Base):
    """Human-in-the-loop approval record gating Calendar scheduling and Prospect emails."""

    __tablename__ = "outbound_approvals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_new_uuid)
    run_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("pipeline_runs.run_id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    sdr_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    lead_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    lead_name: Mapped[str] = mapped_column(String(255), nullable=False)
    company: Mapped[str] = mapped_column(String(255), nullable=False)
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        index=True,
        nullable=False,
        default="pending_approval",
        server_default="pending_approval",
    )
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)

    run: Mapped[PipelineRun] = relationship(back_populates="approvals")


class IdempotencyKey(Base):
    """Idempotency ledger preventing duplicate outbound execution on retries."""

    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    scope: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    response_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)


class AuditEvent(Base):
    """Immutable compliance audit trail for pipeline runs, approvals, CRM updates, and auth."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(
        UTCDateTime(), index=True, nullable=False, default=utcnow
    )
    actor: Mapped[str] = mapped_column(String(255), nullable=False)
    sdr_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    action: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(128), nullable=False)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")


__all__ = [
    "AuditEvent",
    "Base",
    "CompanyResearchCache",
    "IdempotencyKey",
    "LeadRecord",
    "OAuthTokenRecord",
    "OutboundApproval",
    "PipelineRun",
    "RunLog",
    "SDRUser",
    "SuppressionEntry",
    "UTCDateTime",
    "utcnow",
]
