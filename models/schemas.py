"""
Canonical Pydantic v2 domain models, enums, exceptions, and agent output schemas
for the DealPilot multi-agent sales briefing pipeline.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, EmailStr, Field, field_serializer, field_validator


class IntegrationError(RuntimeError):
    """Raised when an external integration fails in live/strict mode."""


class BudgetExceededError(RuntimeError):
    """Raised when a pipeline run exceeds configured LLM call or USD cost budgets."""


class DealStage(StrEnum):
    """Supported CRM pipeline deal stages."""

    PROSPECTING = "prospecting"
    QUALIFIED = "qualified"
    PROPOSAL = "proposal"
    NEGOTIATION = "negotiation"


class ApprovalActionType(StrEnum):
    """External side-effect action types subject to HITL approval."""

    CALENDAR_SCHEDULE = "calendar_schedule"
    PROSPECT_EMAIL = "prospect_email"


class ApprovalStatus(StrEnum):
    """Lifecycle states for an approval-gated outbound action."""

    DRAFTED = "drafted"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    EXECUTED = "executed"
    REJECTED = "rejected"
    FAILED = "failed"


class PipelineRunStatus(StrEnum):
    """Lifecycle states for a DealPilot pipeline execution."""

    QUEUED = "queued"
    RUNNING = "running"
    PENDING_APPROVAL = "pending_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Lead(BaseModel):
    """Canonical CRM lead record."""

    id: str = Field(min_length=1, description="Unique lead identifier")
    name: str = Field(min_length=1, description="Prospect full name")
    company: str = Field(min_length=1, description="Prospect company name")
    email: EmailStr = Field(description="Prospect email address")
    deal_value: float = Field(ge=0.0, allow_inf_nan=False, description="Deal value in USD")
    deal_stage: Literal["prospecting", "qualified", "proposal", "negotiation"] = Field(
        description="Current CRM deal stage"
    )
    last_contact_date: date = Field(description="Date of most recent prospect contact (YYYY-MM-DD)")
    do_not_contact: bool = Field(default=False, description="Opt-out / suppression flag")
    timezone: str = Field(default="UTC", description="Prospect IANA timezone")
    locale: str = Field(default="en", description="Prospect locale code")
    crm_source: str = Field(default="postgres", description="Originating CRM backend identifier")
    external_id: str | None = Field(
        default=None, description="External CRM record ID (e.g., HubSpot contact/deal ID)"
    )
    notes: str | None = Field(default=None, description="Sanitized CRM notes")

    @field_validator("deal_stage", mode="before")
    @classmethod
    def _normalize_deal_stage(cls, value: Any) -> Any:
        if isinstance(value, DealStage):
            return value.value
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("last_contact_date", mode="before")
    @classmethod
    def _parse_last_contact_date(cls, value: Any) -> date:
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date) and not isinstance(value, bool):
            return value
        if isinstance(value, str):
            raw = value.strip()
            if _DATE_RE.fullmatch(raw):
                return datetime.strptime(raw, "%Y-%m-%d").date()
            if "T" in raw or " " in raw:
                return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
            raise ValueError(f"Invalid last_contact_date {value!r}; expected YYYY-MM-DD.")
        raise ValueError(f"Unsupported last_contact_date type: {type(value).__name__}")

    @field_serializer("last_contact_date", when_used="json")
    def _serialize_last_contact_date(self, value: date) -> str:
        return value.isoformat()


class RankedLead(BaseModel):
    """Prioritized CRM lead with deterministic priority score and explanation."""

    lead: Lead
    score: float = Field(
        ge=0.0, le=100.0, allow_inf_nan=False, description="Priority score (0-100)"
    )
    score_reason: str = Field(
        min_length=1, description="Concise explanation of lead priority score"
    )
    priority: int = Field(ge=1, description="1-based priority rank (1 = highest)")


class CRMAgentOutput(BaseModel):
    """Structured output contract for the CRM lead ranking stage."""

    ranked_leads: list[RankedLead] = Field(
        min_length=1, description="Top prioritized leads ordered by score descending"
    )


class CompanyResearch(BaseModel):
    """Structured research dossier for a target prospect company."""

    company: str = Field(min_length=1, description="Researched company name")
    recent_news: list[str] = Field(
        min_length=1,
        max_length=3,
        description="Up to 3 verified recent news highlights",
    )
    pain_points: list[str] = Field(
        min_length=1, description="Business challenges inferred from research"
    )
    talking_points: list[str] = Field(
        min_length=1, description="Actionable SDR conversation starters"
    )
    sources: list[str] = Field(
        min_length=1, description="Verifiable source citations or source metadata"
    )
    search_mode: Literal["tavily", "ddgs", "mock", "cache"] = Field(
        default="mock",
        description="Search source mode used (tavily, ddgs, mock, or cache)",
    )


class ResearchAgentOutput(BaseModel):
    """Structured output contract for the Research Agent."""

    research_results: list[CompanyResearch] = Field(
        min_length=1, description="Research dossiers for all target companies"
    )


class DraftEmailSchema(BaseModel):
    """Base schema for a persona-matched sales outreach email draft."""

    subject: str = Field(
        min_length=1,
        max_length=60,
        description="Specific email subject line, strictly <= 60 characters",
    )
    body: str = Field(
        min_length=1,
        description="Email body text, strictly <= 150 words, matching the SDR persona",
    )
    opening_hook: str = Field(
        min_length=1,
        description="Opening hook sentence grounded in verified company research",
    )
    personalization_notes: str = Field(
        min_length=1,
        description="Brief notes explaining research insights and persona traits applied",
    )

    @field_validator("subject", "opening_hook", "personalization_notes")
    @classmethod
    def _validate_non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Field must not be empty or whitespace only.")
        return value

    @field_validator("body")
    @classmethod
    def _validate_body_word_limit(cls, value: str) -> str:
        words = value.split()
        if not words:
            raise ValueError("Email body must not be empty or whitespace only.")
        if len(words) > 150:
            raise ValueError(f"Email body must be <= 150 words (got {len(words)} words).")
        return value


class LeadEmailDraft(DraftEmailSchema):
    """Email draft bound to a specific CRM lead."""

    lead_id: str = Field(min_length=1, description="Lead ID from ranked_leads")
    lead_name: str = Field(min_length=1, description="Prospect contact name")
    company: str = Field(min_length=1, description="Prospect company name")


class WriterAgentOutput(BaseModel):
    """Structured output contract for the Writer Agent."""

    drafts: list[LeadEmailDraft] = Field(
        min_length=1, description="Personalized email drafts for every prioritized lead"
    )


class CalendarEvent(BaseModel):
    """Follow-up calendar event scheduled or queued for approval."""

    event_id: str = Field(min_length=1, description="Calendar event or approval ID")
    link: str = Field(description="Calendar event link (empty when mock/pending)")
    title: str = Field(min_length=1, description="Calendar event summary/title")
    date: str = Field(
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="Scheduled event date in YYYY-MM-DD format",
    )
    mode: Literal["real", "mock", "dry_run", "pending_approval"] = Field(
        description="Execution mode for the calendar event"
    )

    @field_validator("date")
    @classmethod
    def _validate_calendar_date(cls, value: str) -> str:
        datetime.strptime(value, "%Y-%m-%d")
        return value


class EmailDeliveryResult(BaseModel):
    """Typed delivery result for outbound Gmail/briefing email operations."""

    sent: bool = Field(description="Whether the message was actually sent/logged")
    recipient: str = Field(description="Recipient email address")
    mode: Literal["real", "mock", "dry_run", "blocked"] = Field(
        description="Delivery execution mode"
    )
    message_id: str = Field(default="", description="Provider or mock message ID")
    error: str | None = Field(default=None, description="Failure or block reason if any")


class BriefingItem(BaseModel):
    """Combined per-lead briefing payload used to render the HTML Daily Briefing."""

    priority: int = Field(ge=1)
    score: float = Field(ge=0.0, le=100.0, allow_inf_nan=False)
    lead: Lead
    research: CompanyResearch
    email_draft: LeadEmailDraft
    calendar_schedule: list[CalendarEvent] = Field(default_factory=list)


class SchedulerAgentOutput(BaseModel):
    """Structured output contract for the scheduling & briefing delivery stage."""

    scheduled_events: list[CalendarEvent] = Field(
        default_factory=list,
        description="Scheduled or pending follow-up calendar events across all leads",
    )
    briefing_sent: bool = Field(description="Whether the Daily Briefing email was delivered")
    briefing_mode: Literal["real", "mock", "dry_run", "blocked"] = Field(
        default="mock",
        description="Delivery mode for the Daily Briefing email",
    )
    briefing_recipient: str = Field(
        description="Recipient email address of the Daily Briefing report"
    )
    briefing_html_path: str = Field(
        description="Path or URI of the generated HTML briefing artifact"
    )
    pending_approval_ids: list[str] = Field(
        default_factory=list,
        description="IDs of outbound actions awaiting human-in-the-loop approval",
    )


class SDRPastEmail(BaseModel):
    """Single few-shot example email for an SDR writing persona."""

    subject: str = Field(min_length=1)
    body: str = Field(min_length=1)


class SDRProfile(BaseModel):
    """SDR persona configuration, writing style examples, and approved value propositions."""

    sdr_id: str = Field(min_length=1)
    sdr_name: str = Field(min_length=1)
    email: str = "sdr@example.com"
    timezone: str = "Asia/Bangkok"
    locale: str = "en"
    style_description: str = Field(min_length=1)
    past_emails: list[SDRPastEmail] = Field(default_factory=list)
    approved_value_props: list[str] = Field(default_factory=list)


class RunMetrics(BaseModel):
    """End-to-end telemetry and cost accounting for a pipeline run."""

    run_id: str
    sdr_id: str
    total_latency_seconds: float = Field(ge=0.0)
    agent_latencies_seconds: dict[str, float] = Field(default_factory=dict)
    prompt_tokens: int = Field(default=0, ge=0)
    candidates_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    estimated_cost_usd: float = Field(default=0.0, ge=0.0)
    prompt_hashes: dict[str, str] = Field(default_factory=dict)
    agent_usage: dict[str, dict[str, Any]] = Field(default_factory=dict)


# Backward-compatible schema aliases
LeadSchema = Lead
RankedLeadSchema = RankedLead
CRMAgentOutputSchema = CRMAgentOutput
CompanyResearchSchema = CompanyResearch
ResearchAgentOutputSchema = ResearchAgentOutput
LeadEmailDraftSchema = LeadEmailDraft
WriterAgentOutputSchema = WriterAgentOutput
CalendarEventSchema = CalendarEvent
SchedulerAgentOutputSchema = SchedulerAgentOutput

__all__ = [
    "IntegrationError",
    "BudgetExceededError",
    "DealStage",
    "ApprovalActionType",
    "ApprovalStatus",
    "PipelineRunStatus",
    "Lead",
    "RankedLead",
    "CRMAgentOutput",
    "CompanyResearch",
    "ResearchAgentOutput",
    "DraftEmailSchema",
    "LeadEmailDraft",
    "WriterAgentOutput",
    "CalendarEvent",
    "EmailDeliveryResult",
    "BriefingItem",
    "SchedulerAgentOutput",
    "SDRPastEmail",
    "SDRProfile",
    "RunMetrics",
    "LeadSchema",
    "RankedLeadSchema",
    "CRMAgentOutputSchema",
    "CompanyResearchSchema",
    "ResearchAgentOutputSchema",
    "LeadEmailDraftSchema",
    "WriterAgentOutputSchema",
    "CalendarEventSchema",
    "SchedulerAgentOutputSchema",
]
