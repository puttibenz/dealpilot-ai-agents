"""
Tests for Calendar Tools, Email Briefing Tools, XSS Escaping, Fail-Closed Live Mode,
OAuth Refresh Persistence, and DeterministicBriefingStage (Hybrid HITL).
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from google.adk.agents import LlmAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from sqlalchemy import select
from sqlalchemy.orm import Session

import config
from agents.briefing_stage import DeterministicBriefingStage, create_briefing_stage
from agents.callbacks import PipelineTelemetry
from agents.scheduler_agent import (
    _build_legacy_scheduler_instruction,
    create_scheduler_agent,
)
from db.models import AuditEvent, OutboundApproval, PipelineRun
from models.schemas import IntegrationError, SchedulerAgentOutput
from security.policies import PolicyViolationError
from services.artifact_store import LocalArtifactStore
from tools.calendar_tools import (
    CALENDAR_SCOPES,
    _is_retryable_google_error,
    create_followup_event,
    create_followup_schedule,
    get_google_credentials,
    make_calendar_event_id,
)
from tools.email_tools import (
    _parse_deal_value,
    generate_html_briefing,
    send_briefing_email,
    send_email_via_gmail,
)


def test_generate_html_briefing_xss_escaping_and_currency_parsing() -> None:
    """Verify real <script> and <img> XSS escaping, Priority Score label, and '$185,000' parsing."""
    drafts = [
        {
            "priority": 1,
            "score": 98.2,
            "lead": {
                "id": "lead_001",
                "name": "Alice <script>alert(1)</script> Johnson",
                "company": "Stripe <img src=x onerror=alert(1)>",
                "email": "alice@stripe-demo.example",
                "deal_value": "$185,000",
                "deal_stage": "negotiation",
                "last_contact_date": "2026-12-07",
                "notes": "Enterprise billing analytics.",
            },
            "research": {
                "company": "Stripe",
                "recent_news": ["<script>alert('news')</script> Stripe expands billing"],
                "pain_points": ["Manual reconciliation overhead."],
                "talking_points": ["Congrats on Stripe's global expansion!"],
                "sources": ["Stripe Newsroom"],
                "search_mode": "ddgs",
            },
            "email_draft": {
                "subject": "Enterprise Billing ROI <script>alert(2)</script>",
                "body": "Dear Alice,\n\n<img src=x onerror=alert(1)> Let's connect.\n\nBest regards,\nSomchai",
                "opening_hook": "Following Stripe's expansion...",
                "personalization_notes": "Grounded in global billing news",
            },
            "calendar_schedule": [
                {
                    "title": "Send introductory proposal email: Alice",
                    "date": "2026-12-09",
                    "mode": "pending_approval",
                }
            ],
        }
    ]

    html = generate_html_briefing(
        drafts, sdr_name="Somchai", style_description="Professional, polite"
    )

    assert "DealPilot Daily Sales Briefing Report" in html
    assert "$185,000.00" in html
    assert "Priority Score:" in html
    assert "Win Probability" not in html
    # Strict XSS escaping assertions
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>" not in html.lower()
    assert "<img src=x onerror=alert(1)>" not in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html


def test_calendar_weekend_rollover_date_validation_and_idempotency(
    tmp_path: Path,
) -> None:
    """Verify Sat/Sun -> Monday rollover, strict date/tz validation, dry_run, and RFC base32hex ID."""
    mock_log = tmp_path / "cal.json"

    # Saturday 2026-12-12 -> Monday 2026-12-14
    sat_ev = create_followup_event(
        "Alice Johnson",
        "Intro Email",
        "2026-12-12",
        "Notes",
        integration_mode="mock",
        idempotency_key="run1:lead1:day0",
        mock_log_path=mock_log,
    )
    assert sat_ev["date"] == "2026-12-14"
    assert sat_ev["mode"] == "mock"
    assert re.fullmatch(r"dp[0-9a-v]{32}", sat_ev["event_id"])

    # Sunday 2026-12-13 -> Monday 2026-12-14
    sun_ev = create_followup_event(
        "Alice Johnson",
        "Follow-up #1",
        "2026-12-13",
        "Notes",
        integration_mode="mock",
        mock_log_path=mock_log,
    )
    assert sun_ev["date"] == "2026-12-14"

    # Deterministic idempotency_key deduplicates in mock log
    sat_ev_dup = create_followup_event(
        "Alice Johnson",
        "Intro Email",
        "2026-12-12",
        "Notes",
        integration_mode="mock",
        idempotency_key="run1:lead1:day0",
        mock_log_path=mock_log,
    )
    assert sat_ev_dup["event_id"] == sat_ev["event_id"]
    stored = json.loads(mock_log.read_text(encoding="utf-8"))
    assert len(stored) == 2

    # Dry run does not write to mock log
    dry_ev = create_followup_event(
        "Alice Johnson",
        "Dry Run Event",
        "2026-12-15",
        "Notes",
        integration_mode="mock",
        dry_run=True,
        mock_log_path=mock_log,
    )
    assert dry_ev["mode"] == "dry_run"
    assert len(json.loads(mock_log.read_text(encoding="utf-8"))) == 2

    # 4-step schedule with weekend rollover from Friday 2026-12-11
    schedule = create_followup_schedule(
        "Alice Johnson",
        "Billing ROI",
        185000.0,
        integration_mode="mock",
        ref_date=date(2026, 12, 11),
        idempotency_prefix="sched_1",
        mock_log_path=tmp_path / "sched_cal.json",
    )
    assert len(schedule) == 4
    # Day 0=Fri Dec 11, Day 3=Mon Dec 14, Day 7=Fri Dec 18, Day 14=Fri Dec 25
    assert [ev["date"] for ev in schedule] == [
        "2026-12-11",
        "2026-12-14",
        "2026-12-18",
        "2026-12-25",
    ]

    # Invalid date_str, invalid timezone, and blank idempotency_key raise ValueError
    with pytest.raises(ValueError, match="Invalid date_str"):
        create_followup_event("Alice", "Title", "12/25/2026", "Notes", integration_mode="mock")
    with pytest.raises(ValueError, match="Invalid IANA timezone"):
        create_followup_event(
            "Alice",
            "Title",
            "2026-12-15",
            "Notes",
            integration_mode="mock",
            sdr_timezone="Mars/Olympus",
        )
    with pytest.raises(ValueError, match="idempotency_key"):
        make_calendar_event_id("   ")


def test_integration_mode_live_fails_closed_for_calendar_and_gmail(
    tmp_path: Path,
) -> None:
    """Verify INTEGRATION_MODE=live raises IntegrationError on Calendar and Gmail failures."""
    assert get_google_credentials(integration_mode="mock") is None

    # No credentials in live mode raises IntegrationError (no silent mock fallback!)
    with pytest.raises(IntegrationError, match="Google OAuth credentials are unavailable"):
        get_google_credentials(integration_mode="live", token_path=tmp_path / "missing.json")

    with pytest.raises(IntegrationError):
        create_followup_event(
            "Alice",
            "Intro",
            "2026-12-15",
            "Notes",
            integration_mode="live",
        )

    with pytest.raises(IntegrationError):
        send_briefing_email(
            "<h1>Briefing</h1>",
            "sdr@example.com",
            integration_mode="live",
        )

    # Real Calendar API failure under live mode raises IntegrationError
    fake_creds = MagicMock(valid=True)
    failing_service = MagicMock()
    failing_service.events.return_value.insert.return_value.execute.side_effect = RuntimeError(
        "Calendar 500"
    )
    with (
        patch("tools.calendar_tools.get_google_credentials", return_value=fake_creds),
        patch("tools.calendar_tools._build_google_service", return_value=failing_service),
    ):
        with pytest.raises(IntegrationError, match="Google Calendar API call failed"):
            create_followup_event("Alice", "Intro", "2026-12-15", "Notes", integration_mode="live")

    # Real Gmail API failure under live mode raises IntegrationError
    failing_gmail = MagicMock()
    failing_gmail.users.return_value.messages.return_value.send.return_value.execute.side_effect = (
        RuntimeError("Gmail 500")
    )
    with (
        patch("tools.email_tools.get_google_credentials", return_value=fake_creds),
        patch("tools.email_tools._build_gmail_service", return_value=failing_gmail),
    ):
        with pytest.raises(IntegrationError, match="Failed to send email via Gmail API"):
            send_briefing_email("<h1>Hi</h1>", "sdr@example.com", integration_mode="live")


def test_calendar_409_conflict_idempotent_recovery_and_real_gmail_send() -> None:
    """Verify 409 conflict fetches existing event idempotently and real Gmail send returns mode='real'."""
    fake_creds = MagicMock(valid=True)
    conflict_err = RuntimeError("409 conflict")
    conflict_err.resp = MagicMock(status=409)  # type: ignore[attr-defined]

    cal_service = MagicMock()
    cal_service.events.return_value.insert.return_value.execute.side_effect = conflict_err
    cal_service.events.return_value.get.return_value.execute.return_value = {
        "id": make_calendar_event_id("idem-409"),
        "htmlLink": "https://calendar.google.com/event?eid=existing",
        "summary": "Intro",
    }

    with (
        patch("tools.calendar_tools.get_google_credentials", return_value=fake_creds),
        patch("tools.calendar_tools._build_google_service", return_value=cal_service),
    ):
        res = create_followup_event(
            "Alice",
            "Intro",
            "2026-12-15",
            "Notes",
            integration_mode="live",
            idempotency_key="idem-409",
        )
    assert res["mode"] == "real"
    assert res["link"] == "https://calendar.google.com/event?eid=existing"

    gmail_service = MagicMock()
    gmail_service.users.return_value.messages.return_value.send.return_value.execute.return_value = {
        "id": "gmail_msg_123"
    }
    with (
        patch("tools.email_tools.get_google_credentials", return_value=fake_creds),
        patch("tools.email_tools._build_gmail_service", return_value=gmail_service),
    ):
        delivery = send_email_via_gmail(
            "alice@example.com", "Hello", "Body text", integration_mode="live"
        )
    assert delivery.sent is True
    assert delivery.mode == "real"
    assert delivery.message_id == "gmail_msg_123"


def test_oauth_token_refresh_persistence_via_token_store_callback(
    tmp_path: Path,
) -> None:
    """Verify expired OAuth credentials refresh and persist updated JSON via token_store."""
    saved_tokens: list[str] = []

    class _FakeTokenStore:
        def load(self) -> str:
            return json.dumps({"token": "old", "refresh_token": "ref_123"})

        def save(self, token_json: str) -> None:
            saved_tokens.append(token_json)

    fake_creds = MagicMock()
    fake_creds.valid = False
    fake_creds.expired = True
    fake_creds.refresh_token = "ref_123"

    def _do_refresh(_req: Any) -> None:
        fake_creds.valid = True

    fake_creds.refresh.side_effect = _do_refresh
    fake_creds.to_json.return_value = json.dumps({"token": "new_fresh", "refresh_token": "ref_123"})

    with patch(
        "google.oauth2.credentials.Credentials.from_authorized_user_info",
        return_value=fake_creds,
    ):
        creds = get_google_credentials(
            integration_mode="live",
            scopes=CALENDAR_SCOPES,
            token_path=tmp_path / "token.json",
            token_store=_FakeTokenStore(),
        )

    assert creds is fake_creds
    assert len(saved_tokens) == 1
    assert json.loads(saved_tokens[0])["token"] == "new_fresh"

    # Disk token_path refresh writes updated token atomically to disk
    disk_token = tmp_path / "disk_token.json"
    disk_token.write_text(json.dumps({"token": "old", "refresh_token": "r1"}), encoding="utf-8")
    fake_creds.valid = False
    with patch(
        "google.oauth2.credentials.Credentials.from_authorized_user_file",
        return_value=fake_creds,
    ):
        creds_disk = get_google_credentials(
            integration_mode="live",
            scopes=CALENDAR_SCOPES,
            token_path=disk_token,
        )
    assert creds_disk is fake_creds
    assert json.loads(disk_token.read_text(encoding="utf-8"))["token"] == "new_fresh"

    # Retryable Google error helper & deal value parser edge cases
    err_429 = RuntimeError("rate limited")
    err_429.resp = MagicMock(status=429)  # type: ignore[attr-defined]
    err_400 = RuntimeError("bad req")
    err_400.resp = MagicMock(status=400)  # type: ignore[attr-defined]
    assert _is_retryable_google_error(TimeoutError("t")) is True
    assert _is_retryable_google_error(err_429) is True
    assert _is_retryable_google_error(err_400) is False

    assert _parse_deal_value(None) == 0.0
    assert _parse_deal_value(True) == 0.0
    assert _parse_deal_value("invalid") == 0.0
    assert _parse_deal_value(float("nan")) == 0.0
    assert _parse_deal_value("$250,500.50") == 250500.5


def test_email_dry_run_crlf_rejection_and_mock_isolation(tmp_path: Path) -> None:
    """Verify dry_run returns mode='dry_run', CR/LF headers rejected, and mock writes stay in tmp_path."""
    mock_log = tmp_path / "emails.json"

    dry = send_briefing_email(
        "<h1>Briefing</h1>",
        "sdr@example.com",
        integration_mode="mock",
        dry_run=True,
        mock_log_path=mock_log,
    )
    assert dry.sent is False
    assert dry.mode == "dry_run"
    assert not mock_log.exists()

    sent = send_briefing_email(
        "<h1>Briefing</h1>",
        "sdr@example.com",
        integration_mode="mock",
        mock_log_path=mock_log,
    )
    assert sent.sent is True
    assert sent.mode == "mock"
    assert mock_log.exists()

    # CR/LF injection rejected in subject and recipient
    with pytest.raises(PolicyViolationError, match="CR, LF"):
        send_briefing_email(
            "<h1>Hi</h1>",
            "sdr@example.com\r\nBcc: evil@attacker.com",
            integration_mode="mock",
        )
    with pytest.raises(PolicyViolationError, match="CR, LF"):
        send_email_via_gmail(
            "sdr@example.com",
            "Normal Subject\nBcc: evil@attacker.com",
            "Body",
            integration_mode="mock",
        )


def _briefing_session_state(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "run_id": "run_briefing_001",
        "sdr_id": "sdr_001",
        "recipient_email": "somchai@company.com",
        "output_path": str(tmp_path / "briefing.html"),
        "allowed_output_dir": str(tmp_path),
        "integration_mode": "mock",
        "dry_run": False,
        "auto_send_briefing": True,
        "ranked_leads": {
            "ranked_leads": [
                {
                    "lead": {
                        "id": "lead_001",
                        "name": "Alice Johnson",
                        "company": "Stripe",
                        "email": "alice@stripe-demo.example",
                        "deal_value": 185000.0,
                        "deal_stage": "negotiation",
                        "last_contact_date": "2026-12-23",
                        "notes": "Billing rollout",
                    },
                    "score": 98.0,
                    "score_reason": "High deal value",
                    "priority": 1,
                }
            ]
        },
        "company_research": {
            "research_results": [
                {
                    "company": "Stripe",
                    "recent_news": ["Stripe expands billing workflows"],
                    "pain_points": ["Manual reconciliation overhead."],
                    "talking_points": ["Congrats on Stripe expansion!"],
                    "sources": ["mock:Stripe Newsroom"],
                    "search_mode": "mock",
                }
            ]
        },
        "email_drafts": {
            "drafts": [
                {
                    "lead_id": "lead_001",
                    "lead_name": "Alice Johnson",
                    "company": "Stripe",
                    "subject": "Billing Benchmark for Stripe",
                    "body": "Dear Alice,\n\nLet's connect.\n\nBest regards,\nSomchai",
                    "opening_hook": "Following Stripe's expansion.",
                    "personalization_notes": "Stripe billing hook",
                }
            ]
        },
    }
    state.update(overrides)
    return state


@pytest.mark.asyncio
async def test_deterministic_briefing_stage_hitl_idempotency_and_kill_switch(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify DeterministicBriefingStage queues pending approvals, delivers idempotently, and honors kill switch."""
    monkeypatch.setenv("ALLOWED_BRIEFING_DOMAINS", "company.com")
    config.clear_settings_cache()

    run_row = PipelineRun(run_id="run_briefing_001", sdr_id="sdr_001", status="running")
    db_session.add(run_row)
    db_session.flush()

    store = LocalArtifactStore(tmp_path / "artifacts")
    telemetry = PipelineTelemetry(run_id="run_briefing_001", sdr_id="sdr_001")
    stage = create_briefing_stage(db_session=db_session, artifact_store=store, telemetry=telemetry)
    assert isinstance(stage, DeterministicBriefingStage)

    session_service = InMemorySessionService()
    await session_service.create_session(
        app_name="briefing_app",
        user_id="sdr_001",
        session_id="sess_1",
        state=_briefing_session_state(tmp_path),
    )
    runner = Runner(agent=stage, session_service=session_service, app_name="briefing_app")

    with patch("agents.briefing_stage.send_briefing_email", wraps=send_briefing_email) as spy_send:
        _ = [
            ev
            async for ev in runner.run_async(
                user_id="sdr_001",
                session_id="sess_1",
                new_message=types.Content(role="user", parts=[types.Part(text="Build briefing")]),
            )
        ]
        assert spy_send.call_count == 1

        sess = await session_service.get_session(
            app_name="briefing_app", user_id="sdr_001", session_id="sess_1"
        )
        assert sess is not None
        out = SchedulerAgentOutput.model_validate(sess.state["scheduler_result"])
        assert out.briefing_sent is True
        assert out.briefing_mode == "mock"
        assert len(out.pending_approval_ids) == 2
        assert len(out.scheduled_events) == 4
        assert all(ev.mode == "pending_approval" for ev in out.scheduled_events)
        assert store.exists(out.briefing_html_path)
        assert telemetry.llm_calls == 0

        approvals = list(
            db_session.scalars(
                select(OutboundApproval).where(OutboundApproval.run_id == "run_briefing_001")
            ).all()
        )
        assert len(approvals) == 2
        assert {a.action_type for a in approvals} == {
            "calendar_schedule",
            "prospect_email",
        }
        assert all(a.status == "pending_approval" for a in approvals)

        audit_actions = {ev.action for ev in db_session.scalars(select(AuditEvent)).all()}
        assert "approvals.created" in audit_actions
        assert "briefing.delivered" in audit_actions

        # Re-running with same run_id hits idempotency ledger and does NOT send a second email
        await session_service.create_session(
            app_name="briefing_app",
            user_id="sdr_001",
            session_id="sess_2",
            state=_briefing_session_state(tmp_path),
        )
        _ = [
            ev
            async for ev in runner.run_async(
                user_id="sdr_001",
                session_id="sess_2",
                new_message=types.Content(role="user", parts=[types.Part(text="Retry")]),
            )
        ]
        assert spy_send.call_count == 1

    # Emergency kill switch blocks outbound briefing delivery
    monkeypatch.setenv("EMERGENCY_KILL_SWITCH", "true")
    config.clear_settings_cache()
    await session_service.create_session(
        app_name="briefing_app",
        user_id="sdr_001",
        session_id="sess_kill",
        state=_briefing_session_state(tmp_path, run_id="run_kill_switch"),
    )
    db_session.add(PipelineRun(run_id="run_kill_switch", sdr_id="sdr_001", status="running"))
    db_session.flush()
    with pytest.raises(PolicyViolationError, match="EMERGENCY_KILL_SWITCH"):
        async for _ in runner.run_async(
            user_id="sdr_001",
            session_id="sess_kill",
            new_message=types.Content(role="user", parts=[types.Part(text="Blocked")]),
        ):
            pass


def test_create_scheduler_agent_default_and_legacy_instruction(tmp_path: Path) -> None:
    """Verify create_scheduler_agent defaults to DeterministicBriefingStage and supports legacy mode."""
    stage, toolsets = create_scheduler_agent(use_mcp=False)
    assert isinstance(stage, DeterministicBriefingStage)
    assert toolsets == []

    fake_cal = MagicMock()
    fake_gmail = MagicMock()
    legacy_agent, returned_ts = create_scheduler_agent(
        calendar_toolset=fake_cal, gmail_toolset=fake_gmail
    )
    assert isinstance(legacy_agent, LlmAgent)
    assert returned_ts == [fake_cal, fake_gmail]

    ro_ctx = MagicMock()
    ro_ctx.state = _briefing_session_state(tmp_path)
    instruction = _build_legacy_scheduler_instruction(ro_ctx)
    assert "somchai@company.com" in instruction
    assert "Stripe" in instruction

    ro_ctx_empty = MagicMock()
    ro_ctx_empty.state = {}
    with pytest.raises(ValueError, match="ranked_leads"):
        _build_legacy_scheduler_instruction(ro_ctx_empty)


@pytest.mark.asyncio
async def test_deterministic_briefing_stage_error_and_auto_send_false_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify DeterministicBriefingStage handles missing state keys and auto_send_briefing=False."""
    monkeypatch.setenv("ALLOWED_BRIEFING_DOMAINS", "company.com")
    config.clear_settings_cache()
    stage = create_briefing_stage()
    session_service = InMemorySessionService()
    runner = Runner(agent=stage, session_service=session_service, app_name="briefing_err")

    for missing_key in ("ranked_leads", "company_research", "email_drafts"):
        bad_state = _briefing_session_state(tmp_path)
        bad_state.pop(missing_key)
        sid = f"miss_{missing_key}"
        await session_service.create_session(
            app_name="briefing_err", user_id="sdr_001", session_id=sid, state=bad_state
        )
        with pytest.raises(ValueError, match=missing_key):
            async for _ in runner.run_async(
                user_id="sdr_001",
                session_id=sid,
                new_message=types.Content(role="user", parts=[types.Part(text="Go")]),
            ):
                pass

    # auto_send_briefing=False writes HTML locally without sending email
    no_send_state = _briefing_session_state(
        tmp_path,
        run_id="run_no_send",
        auto_send_briefing=False,
        dry_run=False,
        output_path=str(tmp_path / "no_send.html"),
    )
    await session_service.create_session(
        app_name="briefing_err", user_id="sdr_001", session_id="no_send", state=no_send_state
    )
    _ = [
        ev
        async for ev in runner.run_async(
            user_id="sdr_001",
            session_id="no_send",
            new_message=types.Content(role="user", parts=[types.Part(text="Go")]),
        )
    ]
    sess = await session_service.get_session(
        app_name="briefing_err", user_id="sdr_001", session_id="no_send"
    )
    assert sess is not None
    assert sess.state["scheduler_result"]["briefing_sent"] is False
    assert sess.state["scheduler_result"]["briefing_mode"] == "blocked"
    assert (tmp_path / "no_send.html").is_file()


@pytest.mark.asyncio
async def test_deterministic_briefing_stage_uses_per_sdr_gmail_oauth_store(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify DeterministicBriefingStage loads per-SDR encrypted google_gmail token and persists refreshes."""
    from cryptography.fernet import Fernet

    from models.schemas import EmailDeliveryResult
    from services.oauth_store import OAuthTokenStore

    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("ALLOWED_BRIEFING_DOMAINS", "company.com")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", fernet_key)
    config.clear_settings_cache()

    run_row = PipelineRun(run_id="run_oauth_briefing", sdr_id="sdr_001", status="running")
    db_session.add(run_row)
    db_session.flush()

    oauth_store = OAuthTokenStore(db_session, encryption_key=fernet_key, app_env="dev")
    oauth_store.save_token(
        sdr_id="sdr_001",
        provider="google_gmail",
        token_json={"token": "initial_gmail_tok", "refresh_token": "rt_1"},
        scopes=["https://www.googleapis.com/auth/gmail.send"],
    )

    observed: dict[str, Any] = {}

    def _fake_send_briefing(
        html: str,
        recipient: str,
        *,
        integration_mode: str | None = None,
        dry_run: bool = False,
        allowed_domains: Any = None,
        token_store: Any = None,
    ) -> EmailDeliveryResult:
        assert token_store is not None
        observed["loaded"] = token_store.load()
        token_store.save(json.dumps({"token": "refreshed_gmail_tok", "refresh_token": "rt_1"}))
        return EmailDeliveryResult(
            sent=True,
            recipient=recipient,
            mode="real",
            message_id="gmail_msg_real_01",
        )

    store = LocalArtifactStore(tmp_path / "artifacts")
    stage = create_briefing_stage(db_session=db_session, artifact_store=store)
    session_service = InMemorySessionService()
    runner = Runner(agent=stage, session_service=session_service, app_name="briefing_oauth")
    state = _briefing_session_state(
        tmp_path,
        run_id="run_oauth_briefing",
        integration_mode="auto",
    )
    await session_service.create_session(
        app_name="briefing_oauth", user_id="sdr_001", session_id="s_oauth", state=state
    )

    with patch("agents.briefing_stage.send_briefing_email", side_effect=_fake_send_briefing):
        _ = [
            ev
            async for ev in runner.run_async(
                user_id="sdr_001",
                session_id="s_oauth",
                new_message=types.Content(role="user", parts=[types.Part(text="Go")]),
            )
        ]

    assert observed["loaded"]["token"] == "initial_gmail_tok"
    persisted = oauth_store.load_token("sdr_001", "google_gmail")
    assert persisted is not None
    assert persisted["token"] == "refreshed_gmail_tok"
    sess = await session_service.get_session(
        app_name="briefing_oauth", user_id="sdr_001", session_id="s_oauth"
    )
    assert sess is not None
    assert sess.state["scheduler_result"]["briefing_mode"] == "real"
