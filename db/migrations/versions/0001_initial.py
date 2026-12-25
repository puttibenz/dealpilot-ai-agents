"""Initial schema creating all 10 DealPilot tables.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-25 00:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "sdr_users",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("sdr_id", sa.String(length=64), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=32), server_default="sdr", nullable=False),
        sa.Column(
            "timezone",
            sa.String(length=64),
            server_default="Asia/Bangkok",
            nullable=False,
        ),
        sa.Column("style_json", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_sdr_users_sdr_id", "sdr_users", ["sdr_id"], unique=True)
    op.create_index("ix_sdr_users_email", "sdr_users", ["email"], unique=True)

    op.create_table(
        "leads",
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("external_id", sa.String(length=128), nullable=True),
        sa.Column(
            "crm_source",
            sa.String(length=64),
            server_default="postgres",
            nullable=False,
        ),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("company", sa.String(length=255), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("deal_value", sa.Float(), nullable=False),
        sa.Column("deal_stage", sa.String(length=32), nullable=False),
        sa.Column("last_contact_date", sa.String(length=10), nullable=False),
        sa.Column(
            "do_not_contact",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("timezone", sa.String(length=64), server_default="UTC", nullable=False),
        sa.Column("locale", sa.String(length=16), server_default="en", nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_leads_external_id", "leads", ["external_id"], unique=False)
    op.create_index("ix_leads_company", "leads", ["company"], unique=False)
    op.create_index("ix_leads_email", "leads", ["email"], unique=False)

    op.create_table(
        "suppression_list",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("reason", sa.String(length=512), nullable=False),
        sa.Column("source", sa.String(length=64), server_default="manual", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_suppression_list_email", "suppression_list", ["email"], unique=True)

    op.create_table(
        "oauth_tokens",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("sdr_id", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("scopes", sa.Text(), nullable=False),
        sa.Column("encrypted_token_blob", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("sdr_id", "provider", name="uq_oauth_tokens_sdr_provider"),
    )
    op.create_index("ix_oauth_tokens_sdr_id", "oauth_tokens", ["sdr_id"], unique=False)

    op.create_table(
        "company_research_cache",
        sa.Column("company_key", sa.String(length=255), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("search_mode", sa.String(length=32), server_default="mock", nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("company_key"),
    )
    op.create_index(
        "ix_company_research_cache_expires_at",
        "company_research_cache",
        ["expires_at"],
        unique=False,
    )

    op.create_table(
        "pipeline_runs",
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("sdr_id", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="queued", nullable=False),
        sa.Column("params_json", sa.Text(), nullable=False),
        sa.Column("metrics_json", sa.Text(), nullable=True),
        sa.Column("briefing_artifact_uri", sa.String(length=1024), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("trace_id", sa.String(length=128), nullable=True),
        sa.Column("prompt_hashes_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("run_id"),
    )
    op.create_index("ix_pipeline_runs_sdr_id", "pipeline_runs", ["sdr_id"], unique=False)
    op.create_index("ix_pipeline_runs_status", "pipeline_runs", ["status"], unique=False)

    op.create_table(
        "run_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("level", sa.String(length=16), server_default="INFO", nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["pipeline_runs.run_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_run_logs_run_id", "run_logs", ["run_id"], unique=False)

    op.create_table(
        "outbound_approvals",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("sdr_id", sa.String(length=64), nullable=False),
        sa.Column("lead_id", sa.String(length=128), nullable=False),
        sa.Column("lead_name", sa.String(length=255), nullable=False),
        sa.Column("company", sa.String(length=255), nullable=False),
        sa.Column("action_type", sa.String(length=32), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default="pending_approval",
            nullable=False,
        ),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("result_json", sa.Text(), nullable=True),
        sa.Column("reviewed_by", sa.String(length=255), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["pipeline_runs.run_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_outbound_approvals_run_id", "outbound_approvals", ["run_id"], unique=False)
    op.create_index("ix_outbound_approvals_sdr_id", "outbound_approvals", ["sdr_id"], unique=False)
    op.create_index(
        "ix_outbound_approvals_lead_id", "outbound_approvals", ["lead_id"], unique=False
    )
    op.create_index("ix_outbound_approvals_status", "outbound_approvals", ["status"], unique=False)

    op.create_table(
        "idempotency_keys",
        sa.Column("key", sa.String(length=255), nullable=False),
        sa.Column("scope", sa.String(length=64), nullable=False),
        sa.Column("response_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )
    op.create_index("ix_idempotency_keys_scope", "idempotency_keys", ["scope"], unique=False)

    op.create_table(
        "audit_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(length=255), nullable=False),
        sa.Column("sdr_id", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=128), nullable=False),
        sa.Column("resource_type", sa.String(length=64), nullable=False),
        sa.Column("resource_id", sa.String(length=128), nullable=False),
        sa.Column("metadata_json", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_audit_events_timestamp", "audit_events", ["timestamp"], unique=False)
    op.create_index("ix_audit_events_sdr_id", "audit_events", ["sdr_id"], unique=False)
    op.create_index("ix_audit_events_action", "audit_events", ["action"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_audit_events_action", table_name="audit_events")
    op.drop_index("ix_audit_events_sdr_id", table_name="audit_events")
    op.drop_index("ix_audit_events_timestamp", table_name="audit_events")
    op.drop_table("audit_events")

    op.drop_index("ix_idempotency_keys_scope", table_name="idempotency_keys")
    op.drop_table("idempotency_keys")

    op.drop_index("ix_outbound_approvals_status", table_name="outbound_approvals")
    op.drop_index("ix_outbound_approvals_lead_id", table_name="outbound_approvals")
    op.drop_index("ix_outbound_approvals_sdr_id", table_name="outbound_approvals")
    op.drop_index("ix_outbound_approvals_run_id", table_name="outbound_approvals")
    op.drop_table("outbound_approvals")

    op.drop_index("ix_run_logs_run_id", table_name="run_logs")
    op.drop_table("run_logs")

    op.drop_index("ix_pipeline_runs_status", table_name="pipeline_runs")
    op.drop_index("ix_pipeline_runs_sdr_id", table_name="pipeline_runs")
    op.drop_table("pipeline_runs")

    op.drop_index("ix_company_research_cache_expires_at", table_name="company_research_cache")
    op.drop_table("company_research_cache")

    op.drop_index("ix_oauth_tokens_sdr_id", table_name="oauth_tokens")
    op.drop_table("oauth_tokens")

    op.drop_index("ix_suppression_list_email", table_name="suppression_list")
    op.drop_table("suppression_list")

    op.drop_index("ix_leads_email", table_name="leads")
    op.drop_index("ix_leads_company", table_name="leads")
    op.drop_index("ix_leads_external_id", table_name="leads")
    op.drop_table("leads")

    op.drop_index("ix_sdr_users_email", table_name="sdr_users")
    op.drop_index("ix_sdr_users_sdr_id", table_name="sdr_users")
    op.drop_table("sdr_users")
