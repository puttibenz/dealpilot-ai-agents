"""
Deterministic Briefing Stage — Stage 4 (Zero LLM Tokens)
Losslessly joins ranked_leads + company_research + email_drafts into BriefingItem records,
renders autoescaped HTML via Jinja2, persists HTML via ArtifactStore or path-contained atomic write,
enforces Hybrid HITL approval queuing (Calendar & Prospect Emails -> PENDING_APPROVAL),
and delivers the internal Daily Briefing email to the SDR with domain allowlist, kill-switch,
and idempotency guards.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import tempfile
from collections.abc import AsyncGenerator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from google.adk.agents import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types

from agents.callbacks import PipelineTelemetry, safe_state_dict
from agents.writer_agent import load_sdr_style
from config import PROJECT_ROOT, get_settings
from mcp_servers.factory import resolve_data_path
from models.schemas import (
    BriefingItem,
    CalendarEvent,
    CompanyResearch,
    CRMAgentOutput,
    ResearchAgentOutput,
    SchedulerAgentOutput,
    SDRProfile,
    WriterAgentOutput,
)
from security.policies import (
    assert_briefing_recipient_allowed,
    assert_outbound_enabled,
)
from tools.calendar_tools import make_calendar_event_id
from tools.email_tools import generate_html_briefing, send_briefing_email
from utils.logging import log_info, log_warning

_BRIEFING_IDEMPOTENCY_SCOPE = "briefing_delivery"
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _next_business_day(target_date: date) -> date:
    """Roll Saturday -> Monday (+2d) and Sunday -> Monday (+1d)."""
    weekday = target_date.weekday()
    if weekday == 5:
        return target_date + timedelta(days=2)
    if weekday == 6:
        return target_date + timedelta(days=1)
    return target_date


def _resolve_timezone(tz_name: str) -> ZoneInfo:
    cleaned = (tz_name or "Asia/Bangkok").strip()
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        log_warning("Unknown timezone '%s'; falling back to UTC.", cleaned)
        return ZoneInfo("UTC")


def _build_proposed_schedule(
    *,
    run_id: str,
    lead_id: str,
    lead_name: str,
    sdr_timezone: str,
    dry_run: bool,
    ref_date: date | None = None,
) -> list[CalendarEvent]:
    """
    Build the 4-step business-day-rolled proposed Calendar follow-up cadence
    (Day 0, Day 3, Day 7, Day 14) WITHOUT mutating Google Calendar.
    """
    tz = _resolve_timezone(sdr_timezone)
    base_date = ref_date if ref_date is not None else datetime.now(tz).date()
    mode: Literal["dry_run", "pending_approval"] = "dry_run" if dry_run else "pending_approval"
    intervals = (
        (0, f"Send introductory proposal email: {lead_name}"),
        (3, f"Follow-up #1: {lead_name}"),
        (7, f"Follow-up #2: {lead_name}"),
        (14, f"Break-up Email: {lead_name}"),
    )

    events: list[CalendarEvent] = []
    for days, title in intervals:
        scheduled_date = _next_business_day(base_date + timedelta(days=days))
        event_id = make_calendar_event_id(f"{run_id}:{lead_id}:day_{days}")
        events.append(
            CalendarEvent(
                event_id=event_id,
                link="",
                title=title,
                date=scheduled_date.strftime("%Y-%m-%d"),
                mode=mode,
            )
        )
    return events


def _lookup_research(
    company: str,
    research_by_exact: dict[str, CompanyResearch],
    research_by_slug: dict[str, CompanyResearch],
) -> CompanyResearch:
    exact_key = company.lower().strip()
    if exact_key in research_by_exact:
        return research_by_exact[exact_key]

    slug = _NON_ALNUM_RE.sub("", exact_key)
    if slug and slug in research_by_slug:
        return research_by_slug[slug]

    raise ValueError(
        f"Briefing stage failed: missing company research dossier for company '{company}'."
    )


def _atomic_write_html(dest_path: Path, html_content: str) -> str:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dest_path.parent),
        prefix=f".{dest_path.name}_",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(html_content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, dest_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return str(dest_path)


class DeterministicBriefingStage(BaseAgent):
    """
    Zero-LLM ADK BaseAgent performing lossless JSON joining, autoescaped HTML briefing
    rendering, ArtifactStore persistence, HITL approval queuing, and policy-enforced
    internal SDR briefing email delivery.
    """

    name: str = "scheduler_agent"
    description: str = (
        "Deterministic lossless briefing join, HTML rendering, HITL approval queuing, "
        "and SDR briefing delivery (zero LLM tokens)."
    )
    db_session: Any = None
    artifact_store: Any = None

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        settings = get_settings()
        state = ctx.session.state if ctx.session is not None else {}

        ranked_raw = safe_state_dict(state, "ranked_leads")
        research_raw = safe_state_dict(state, "company_research")
        drafts_raw = safe_state_dict(state, "email_drafts")

        if ranked_raw is None:
            raise ValueError("Briefing stage failed: session.state['ranked_leads'] is missing.")
        if research_raw is None:
            raise ValueError("Briefing stage failed: session.state['company_research'] is missing.")
        if drafts_raw is None:
            raise ValueError("Briefing stage failed: session.state['email_drafts'] is missing.")

        crm_out = CRMAgentOutput.model_validate(ranked_raw)
        research_out = ResearchAgentOutput.model_validate(research_raw)
        writer_out = WriterAgentOutput.model_validate(drafts_raw)

        sdr_profile_raw = safe_state_dict(state, "sdr_profile")
        if isinstance(sdr_profile_raw, dict):
            sdr_profile = SDRProfile.model_validate(sdr_profile_raw)
        else:
            sdr_id = str(state.get("sdr_id") or settings.default_sdr_id)
            sdr_profile = SDRProfile.model_validate(load_sdr_style(sdr_id))

        run_id = str(state.get("run_id") or ctx.invocation_id)
        recipient_email = str(state.get("recipient_email") or settings.briefing_recipient_email)
        output_path = str(state.get("output_path") or settings.briefing_output_path)
        integration_mode = (
            str(state.get("integration_mode") or settings.integration_mode).strip().lower()
        )
        dry_run = bool(state.get("dry_run", False))
        auto_send_briefing = (
            bool(state["auto_send_briefing"])
            if "auto_send_briefing" in state and state["auto_send_briefing"] is not None
            else bool(settings.auto_send_briefing)
        )

        # 1. Lossless Python dict join by normalized lead_id & company
        research_by_exact: dict[str, CompanyResearch] = {}
        research_by_slug: dict[str, CompanyResearch] = {}
        for res in research_out.research_results:
            exact = res.company.lower().strip()
            research_by_exact[exact] = res
            slug = _NON_ALNUM_RE.sub("", exact)
            if slug:
                research_by_slug[slug] = res

        draft_by_lead_id = {draft.lead_id.strip(): draft for draft in writer_out.drafts}

        briefing_items: list[BriefingItem] = []
        all_events: list[CalendarEvent] = []

        for ranked_lead in crm_out.ranked_leads:
            lead = ranked_lead.lead
            draft = draft_by_lead_id.get(lead.id.strip())
            if draft is None:
                raise ValueError(
                    f"Briefing stage failed: missing email draft for lead_id '{lead.id}'."
                )

            research = _lookup_research(lead.company, research_by_exact, research_by_slug)
            proposed_schedule = _build_proposed_schedule(
                run_id=run_id,
                lead_id=lead.id,
                lead_name=lead.name,
                sdr_timezone=sdr_profile.timezone,
                dry_run=dry_run,
            )
            all_events.extend(proposed_schedule)

            briefing_items.append(
                BriefingItem(
                    priority=ranked_lead.priority,
                    score=ranked_lead.score,
                    lead=lead,
                    research=research,
                    email_draft=draft,
                    calendar_schedule=proposed_schedule,
                )
            )

        # 2. Render autoescaped HTML Daily Briefing
        html_content = await asyncio.to_thread(
            generate_html_briefing,
            briefing_items,
            sdr_profile.sdr_name,
            sdr_profile.style_description,
        )

        # 3. Persist HTML artifact (ArtifactStore or path-contained local atomic write)
        briefing_html_path = await self._persist_html_artifact(
            html_content=html_content,
            output_path=output_path,
            sdr_id=sdr_profile.sdr_id,
            run_id=run_id,
            state=state,
            settings=settings,
        )

        # 4. Hybrid HITL: Queue PENDING_APPROVAL rows when DB session is available
        #    (NEVER mutates Google Calendar or emails prospects automatically!)
        pending_approval_ids: list[str] = []
        if self.db_session is not None:
            from services.approval_service import create_pending_approvals

            pending_approval_ids = list(
                await _maybe_await(
                    create_pending_approvals(
                        self.db_session,
                        run_id=run_id,
                        sdr_id=sdr_profile.sdr_id,
                        items=briefing_items,
                        sdr_timezone=sdr_profile.timezone,
                    )
                )
            )

        # 5. Internal Daily Briefing email to SDR with policy & idempotency enforcement
        validated_recipient = assert_briefing_recipient_allowed(
            recipient_email,
            settings.allowed_briefing_domains,
            app_env=settings.app_env,
        )

        briefing_sent: bool
        briefing_mode: Literal["real", "mock", "dry_run", "blocked"]

        if not auto_send_briefing:
            briefing_sent = False
            briefing_mode = "dry_run" if dry_run else "blocked"
        else:
            assert_outbound_enabled(
                kill_switch=settings.emergency_kill_switch,
                dry_run=dry_run,
            )
            briefing_sent, briefing_mode = await self._deliver_briefing_email(
                html_content=html_content,
                recipient=validated_recipient,
                run_id=run_id,
                sdr_id=sdr_profile.sdr_id,
                integration_mode=integration_mode,
                dry_run=dry_run,
                allowed_domains=settings.allowed_briefing_domains,
            )

        output = SchedulerAgentOutput(
            scheduled_events=all_events,
            briefing_sent=briefing_sent,
            briefing_mode=briefing_mode,
            briefing_recipient=validated_recipient,
            briefing_html_path=briefing_html_path,
            pending_approval_ids=pending_approval_ids,
        )
        payload = output.model_dump(mode="json")

        log_info(
            "DeterministicBriefingStage completed (items=%d, approvals=%d, briefing_mode=%s, sent=%s, zero LLM tokens).",
            len(briefing_items),
            len(pending_approval_ids),
            briefing_mode,
            briefing_sent,
        )

        yield Event(
            invocation_id=ctx.invocation_id,
            author=self.name,
            actions=EventActions(state_delta={"scheduler_result": payload}),
            content=types.Content(
                role="model",
                parts=[types.Part(text=json.dumps(payload, ensure_ascii=False))],
            ),
        )

    async def _persist_html_artifact(
        self,
        *,
        html_content: str,
        output_path: str,
        sdr_id: str,
        run_id: str,
        state: Any,
        settings: Any,
    ) -> str:
        artifact_name = Path(output_path).name or f"briefing_{sdr_id}_{run_id}.html"
        if not artifact_name.lower().endswith(".html"):
            artifact_name = f"{artifact_name}.html"

        if self.artifact_store is not None:
            saved = await _maybe_await(self.artifact_store.save_html(artifact_name, html_content))
            return str(saved)

        if settings.artifact_backend == "gcs" or bool(state.get("use_artifact_store")):
            from services.artifact_store import get_artifact_store

            store = get_artifact_store(settings)
            saved = await _maybe_await(store.save_html(artifact_name, html_content))
            return str(saved)

        raw_allowed_dir = state.get("allowed_output_dir")
        allowed_dir = Path(str(raw_allowed_dir)) if raw_allowed_dir else (PROJECT_ROOT / "data")
        resolved_dest = resolve_data_path(
            output_path,
            allowed_dir=allowed_dir,
            allowed_suffixes=(".html",),
        )
        return await asyncio.to_thread(_atomic_write_html, resolved_dest, html_content)

    async def _deliver_briefing_email(
        self,
        *,
        html_content: str,
        recipient: str,
        run_id: str,
        sdr_id: str,
        integration_mode: str,
        dry_run: bool,
        allowed_domains: list[str],
    ) -> tuple[bool, Literal["real", "mock", "dry_run", "blocked"]]:
        idem_key = f"briefing:{run_id}"

        if self.db_session is not None:
            from services.approval_service import (
                check_idempotency,
                record_audit_event,
                save_idempotency,
            )

            existing = await _maybe_await(
                check_idempotency(self.db_session, idem_key, _BRIEFING_IDEMPOTENCY_SCOPE)
            )
            if isinstance(existing, dict):
                cached_mode = str(existing.get("mode", "mock"))
                valid_mode: Literal["real", "mock", "dry_run", "blocked"] = (
                    cached_mode  # type: ignore[assignment]
                    if cached_mode in {"real", "mock", "dry_run", "blocked"}
                    else "mock"
                )
                return bool(existing.get("sent", False)), valid_mode

            gmail_token_store: Any = None
            refreshed_tokens: list[str | dict[str, Any]] = []
            oauth_adapter: Any = None
            try:
                from sqlalchemy import select as sa_select

                from db.models import OAuthTokenRecord
                from services.oauth_store import OAuthTokenStore
                from tools.calendar_tools import GMAIL_SCOPES

                has_token = self.db_session.scalar(
                    sa_select(OAuthTokenRecord.id).where(
                        OAuthTokenRecord.sdr_id == sdr_id,
                        OAuthTokenRecord.provider == "google_gmail",
                    )
                )
                if has_token is not None:
                    settings = get_settings()
                    oauth_adapter = OAuthTokenStore(
                        self.db_session,
                        encryption_key=settings.token_encryption_key_value,
                        app_env=settings.app_env,
                    ).build_refresh_saver(sdr_id, "google_gmail", scopes=GMAIL_SCOPES)
                    loaded_token = oauth_adapter.load()
                    if loaded_token:

                        class _ThreadSafeBriefingTokenAdapter:
                            def load(self) -> dict[str, Any]:
                                return dict(loaded_token)

                            def save(self, token_json: str | dict[str, Any]) -> None:
                                refreshed_tokens.append(token_json)

                            def __call__(self, token_json: str | dict[str, Any]) -> None:
                                self.save(token_json)

                        gmail_token_store = _ThreadSafeBriefingTokenAdapter()
            except Exception as exc:
                log_warning("Could not load per-SDR Gmail OAuth token for %s: %s", sdr_id, exc)

            delivery = await asyncio.to_thread(
                send_briefing_email,
                html_content,
                recipient,
                integration_mode=integration_mode,
                dry_run=dry_run,
                allowed_domains=allowed_domains,
                token_store=gmail_token_store,
            )
            if refreshed_tokens and oauth_adapter is not None:
                oauth_adapter.save(refreshed_tokens[-1])
            save_idem_fn: Any = save_idempotency
            await _maybe_await(
                save_idem_fn(
                    self.db_session,
                    idem_key,
                    _BRIEFING_IDEMPOTENCY_SCOPE,
                    delivery.model_dump(mode="json"),
                )
            )
            audit_fn: Any = record_audit_event
            await _maybe_await(
                audit_fn(
                    self.db_session,
                    actor="system",
                    sdr_id=sdr_id,
                    action="briefing.delivered" if delivery.sent else "briefing.prepared",
                    resource_type="pipeline_run",
                    resource_id=run_id,
                    metadata={
                        "mode": delivery.mode,
                        "sent": delivery.sent,
                        "message_id": delivery.message_id,
                    },
                )
            )
            return delivery.sent, delivery.mode

        delivery = await asyncio.to_thread(
            send_briefing_email,
            html_content,
            recipient,
            integration_mode=integration_mode,
            dry_run=dry_run,
            allowed_domains=allowed_domains,
        )
        return delivery.sent, delivery.mode


def create_briefing_stage(
    *,
    db_session: Any = None,
    artifact_store: Any = None,
    telemetry: PipelineTelemetry | None = None,
) -> DeterministicBriefingStage:
    """Create a zero-LLM DeterministicBriefingStage with optional telemetry callbacks."""
    return DeterministicBriefingStage(
        db_session=db_session,
        artifact_store=artifact_store,
        before_agent_callback=(telemetry.before_agent_callback if telemetry is not None else None),
        after_agent_callback=(telemetry.after_agent_callback if telemetry is not None else None),
    )


__all__ = [
    "DeterministicBriefingStage",
    "create_briefing_stage",
]
