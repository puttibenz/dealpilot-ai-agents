"""
Calendar Tools — Google Calendar API Integration with local mock fallback.
All logging writes strictly to stderr for MCP stdio safety.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from utils.logging import log_error, log_info, log_warning

SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/gmail.send",
]

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _resolve_integration_mode(integration_mode: str | None = None) -> str:
    mode = (integration_mode or os.getenv("INTEGRATION_MODE", "auto")).strip().lower()
    if mode in {"auto", "live", "mock"}:
        return mode
    return "auto"


def get_google_credentials(
    integration_mode: str | None = None,
) -> Optional[Credentials]:
    """
    Load or request OAuth credentials for Google APIs (Calendar & Gmail).
    Returns None immediately when INTEGRATION_MODE=mock or credentials are absent.
    Interactive browser OAuth is disabled unless ALLOW_INTERACTIVE_OAUTH=true.
    """
    if _resolve_integration_mode(integration_mode) == "mock":
        log_info("INTEGRATION_MODE=mock active; skipping Google OAuth.")
        return None

    env_cred_path = os.getenv("GMAIL_CREDENTIALS_PATH", "").strip()
    possible_paths = [
        Path(env_cred_path) if env_cred_path else None,
        Path("agents/credentials/client_secret.json"),
        Path("credentials/client_secret.json"),
        PROJECT_ROOT / "agents" / "credentials" / "client_secret.json",
        PROJECT_ROOT / "credentials" / "client_secret.json",
    ]

    client_secret_path: Optional[Path] = None
    for candidate in possible_paths:
        if candidate and candidate.exists():
            client_secret_path = candidate
            break

    if not client_secret_path:
        for candidate in PROJECT_ROOT.rglob("client_secret.json"):
            client_secret_path = candidate
            break

    if not client_secret_path:
        log_warning("client_secret.json not found. Operating in local Mock Mode.")
        return None

    token_path = PROJECT_ROOT / "token.json"
    creds: Optional[Credentials] = None

    if token_path.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
        except Exception as exc:
            log_warning(f"Failed to load token.json: {exc}")

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception as exc:
                log_warning(f"Refresh token expired or failed: {exc}")
                creds = None

        if not creds:
            allow_interactive = (
                os.getenv("ALLOW_INTERACTIVE_OAUTH", "false").strip().lower() == "true"
            )
            if not allow_interactive:
                log_warning(
                    "No valid token.json and ALLOW_INTERACTIVE_OAUTH=false; using Mock Mode."
                )
                return None

            try:
                flow = InstalledAppFlow.from_client_secrets_file(
                    str(client_secret_path), SCOPES
                )
                creds = flow.run_local_server(port=0)
                with open(token_path, "w", encoding="utf-8") as token_file:
                    token_file.write(creds.to_json())
            except Exception as exc:
                log_error(f"Failed to authorize OAuth: {exc}")
                return None

    return creds


def create_followup_event(
    lead_name: str,
    event_title: str,
    date_str: str,
    notes: str,
    integration_mode: str | None = None,
) -> dict:
    """
    Create a follow-up event in Google Calendar or log to local mock file (data/mock_calendar.json).
    """
    creds = get_google_credentials(integration_mode=integration_mode)

    try:
        event_date = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        event_date = datetime.now() + timedelta(days=1)
        date_str = event_date.strftime("%Y-%m-%d")

    start_time = f"{date_str}T09:00:00"
    end_time = f"{date_str}T09:30:00"

    if creds:
        try:
            service = build("calendar", "v3", credentials=creds)
            calendar_id = os.getenv("CALENDAR_ID", "primary").strip() or "primary"
            event_body = {
                "summary": event_title,
                "description": (
                    f"DealPilot Auto-scheduled follow-up for {lead_name}.\nNotes: {notes}"
                ),
                "start": {"dateTime": start_time, "timeZone": "Asia/Bangkok"},
                "end": {"dateTime": end_time, "timeZone": "Asia/Bangkok"},
                "reminders": {
                    "useDefault": False,
                    "overrides": [{"method": "popup", "minutes": 30}],
                },
            }
            event = (
                service.events().insert(calendarId=calendar_id, body=event_body).execute()
            )
            log_info(
                f"Google Calendar Event Created: {event.get('summary')} ({date_str})"
            )
            return {
                "success": True,
                "event_id": event.get("id"),
                "link": event.get("htmlLink"),
                "title": event_title,
                "date": date_str,
                "mode": "real",
            }
        except Exception as exc:
            log_warning(
                f"Failed to call Google Calendar API: {exc}. Falling back to Mock Mode."
            )

    mock_dir = PROJECT_ROOT / "data"
    mock_dir.mkdir(exist_ok=True)
    mock_file = mock_dir / "mock_calendar.json"

    calendar_events = []
    if mock_file.exists():
        try:
            with open(mock_file, "r", encoding="utf-8") as f:
                calendar_events = json.load(f)
        except Exception:
            calendar_events = []

    mock_event = {
        "event_id": (
            f"mock_{int(datetime.now().timestamp())}_"
            f"{lead_name.replace(' ', '_').lower()}_{date_str}"
        ),
        "title": event_title,
        "lead_name": lead_name,
        "start_time": start_time,
        "end_time": end_time,
        "notes": notes,
        "created_at": datetime.now().isoformat(),
    }
    calendar_events.append(mock_event)

    with open(mock_file, "w", encoding="utf-8") as f:
        json.dump(calendar_events, f, ensure_ascii=False, indent=2)

    log_info(f"Mock Calendar Event Saved: {event_title} on {date_str}")
    return {
        "success": True,
        "event_id": mock_event["event_id"],
        "link": "https://calendar.google.com/mock-preview",
        "title": event_title,
        "date": date_str,
        "mode": "mock",
    }


def create_followup_schedule(
    lead_name: str,
    email_subject: str,
    deal_value: float,
    integration_mode: str | None = None,
) -> List[dict]:
    """
    Create a 4-step follow-up sequence (Day 0, Day 3, Day 7, Day 14) logged to calendar.
    """
    ref_date = datetime.now()
    schedule_events: List[dict] = []

    intervals = [
        (
            0,
            f"Send introductory proposal email: {lead_name}",
            f"Send first email with subject '{email_subject}' for deal value ${deal_value:,.2f}",
        ),
        (
            3,
            f"Follow-up #1: {lead_name}",
            "Check for replies and send first follow-up email if no response received.",
        ),
        (
            7,
            f"Follow-up #2: {lead_name}",
            "Send second follow-up email to reinforce value proposition.",
        ),
        (
            14,
            f"Break-up Email: {lead_name}",
            "Send final break-up email to close or defer this opportunity.",
        ),
    ]

    for days, title, notes in intervals:
        target_date = ref_date + timedelta(days=days)
        date_str = target_date.strftime("%Y-%m-%d")
        event_result = create_followup_event(
            lead_name=lead_name,
            event_title=title,
            date_str=date_str,
            notes=notes,
            integration_mode=integration_mode,
        )
        schedule_events.append(event_result)

    return schedule_events
