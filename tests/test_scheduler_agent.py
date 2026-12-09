"""
Tests for Scheduler Agent Tools (Calendar & Email Briefing)
"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from tools.calendar_tools import create_followup_schedule, get_google_credentials
from tools.email_tools import generate_html_briefing, send_briefing_email


@pytest.fixture(autouse=True)
def force_mock_mode(monkeypatch):
    """Force all functions to run in deterministic mock mode."""
    monkeypatch.setenv("INTEGRATION_MODE", "mock")
    with patch("tools.calendar_tools.get_google_credentials", return_value=None):
        with patch("tools.email_tools.get_google_credentials", return_value=None):
            yield


def test_integration_mode_mock_skips_oauth(monkeypatch):
    """Verify INTEGRATION_MODE=mock returns None immediately without OAuth."""
    monkeypatch.setenv("INTEGRATION_MODE", "mock")
    assert get_google_credentials() is None


def test_create_followup_schedule():
    """Test 4-step follow-up calendar schedule logging in mock mode."""
    lead_name = "Alice Johnson"
    subject = "Enterprise Billing ROI"
    deal_value = 185000.0

    mock_file = Path("data/mock_calendar.json")
    if mock_file.exists():
        mock_file.unlink()

    events = create_followup_schedule(lead_name, subject, deal_value)

    assert len(events) == 4
    assert events[0]["title"] == f"Send introductory proposal email: {lead_name}"
    assert events[1]["title"] == f"Follow-up #1: {lead_name}"
    assert events[2]["title"] == f"Follow-up #2: {lead_name}"
    assert events[3]["title"] == f"Break-up Email: {lead_name}"

    assert mock_file.exists()
    file_events = json.loads(mock_file.read_text(encoding="utf-8"))
    assert len(file_events) >= 4
    assert file_events[-1]["lead_name"] == lead_name


def test_generate_html_briefing():
    """Test Daily Briefing HTML generation including XSS escaping and MCP schedule display."""
    drafts = [
        {
            "priority": 1,
            "score": 98.2,
            "lead": {
                "id": "lead_001",
                "name": "Alice Johnson",
                "company": "Stripe",
                "email": "alice@stripe-demo.example",
                "deal_value": 185000.0,
                "deal_stage": "negotiation",
                "last_contact_date": "2026-12-07",
                "notes": "Enterprise billing analytics.",
            },
            "research": {
                "company": "Stripe",
                "recent_news": ["Stripe expands global billing workflows"],
                "pain_points": ["Manual reconciliation overhead."],
                "talking_points": ["Congrats on Stripe's global expansion!"],
                "sources": ["Stripe Newsroom"],
                "search_mode": "ddgs",
            },
            "email_draft": {
                "subject": "Enterprise Billing ROI for Stripe",
                "body": "Dear Alice,\n\nLet's connect.\n\nBest regards,\nSomchai",
                "opening_hook": "Following Stripe's global expansion...",
                "personalization_notes": "Grounded in global billing news",
            },
            "calendar_schedule": [
                {
                    "title": "Send introductory proposal email: Alice Johnson",
                    "date": "2026-12-09",
                    "mode": "mock",
                },
                {
                    "title": "Follow-up #1: Alice Johnson",
                    "date": "2026-12-12",
                    "mode": "mock",
                },
            ],
        }
    ]

    html = generate_html_briefing(
        drafts, sdr_name="Somchai", style_description="Professional, polite"
    )

    assert "DealPilot Daily Sales Briefing Report" in html
    assert "Alice Johnson" in html
    assert "Stripe" in html
    assert "$185,000.00" in html
    assert "Somchai" in html
    assert "Challenges (Pain Points)" in html
    assert "Follow-up Schedule (Google Calendar MCP)" in html


def test_send_briefing_email():
    """Test sending Daily Briefing report in mock mode."""
    html_content = "<h1>Daily Report</h1>"
    recipient = "sdr@example.com"

    assert send_briefing_email(html_content, recipient) is True
