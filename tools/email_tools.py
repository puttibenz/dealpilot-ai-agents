"""
Email Tools — Gmail API Integration with local mock fallback & HTML Briefing renderer.
All logging writes strictly to stderr for MCP stdio safety.
"""

from __future__ import annotations

import base64
import html as html_lib
import json
from datetime import datetime
from email.header import Header
from email.mime.text import MIMEText
from pathlib import Path

from googleapiclient.discovery import build

from tools.calendar_tools import PROJECT_ROOT, get_google_credentials
from utils.logging import log_info, log_warning


def _esc(value: object) -> str:
    return html_lib.escape(str(value or ""))


def send_email_via_gmail(
    to: str, subject: str, body: str, integration_mode: str | None = None
) -> bool:
    """
    Send email via real Gmail API or log to local mock file (data/mock_emails_sent.json).
    """
    creds = get_google_credentials(integration_mode=integration_mode)

    if creds:
        try:
            service = build("gmail", "v1", credentials=creds)
            message = MIMEText(body, "plain", "utf-8")
            message["to"] = to
            message["subject"] = Header(subject, "utf-8").encode()

            raw_message = base64.urlsafe_b64encode(message.as_bytes()).decode()
            send_result = (
                service.users()
                .messages()
                .send(userId="me", body={"raw": raw_message})
                .execute()
            )
            log_info(
                f"Email sent via Gmail API: {subject} to {to} (ID: {send_result.get('id')})"
            )
            return True
        except Exception as exc:
            log_warning(
                f"Failed to send email via Gmail API: {exc}. Falling back to Mock Mode."
            )

    mock_dir = PROJECT_ROOT / "data"
    mock_dir.mkdir(exist_ok=True)
    mock_file = mock_dir / "mock_emails_sent.json"

    sent_emails = []
    if mock_file.exists():
        try:
            with open(mock_file, "r", encoding="utf-8") as f:
                sent_emails = json.load(f)
        except Exception:
            sent_emails = []

    mock_email = {
        "email_id": (
            f"mock_email_{int(datetime.now().timestamp())}_"
            f"{to.replace('@', '_').replace('.', '_')}"
        ),
        "to": to,
        "subject": subject,
        "body": body,
        "sent_at": datetime.now().isoformat(),
    }
    sent_emails.append(mock_email)

    with open(mock_file, "w", encoding="utf-8") as f:
        json.dump(sent_emails, f, ensure_ascii=False, indent=2)

    log_info(f"Mock Email logged to data/mock_emails_sent.json: {subject} to {to}")
    return True


def send_briefing_email(
    html: str, recipient: str, integration_mode: str | None = None
) -> bool:
    """
    Send Daily Briefing HTML report to SDR via Gmail API or local mock log.
    """
    creds = get_google_credentials(integration_mode=integration_mode)
    subject = "DealPilot: Daily Sales Briefing Report"

    if creds:
        try:
            service = build("gmail", "v1", credentials=creds)
            message = MIMEText(html, "html", "utf-8")
            message["to"] = recipient
            message["subject"] = Header(subject, "utf-8").encode()

            raw_message = base64.urlsafe_b64encode(message.as_bytes()).decode()
            send_result = (
                service.users()
                .messages()
                .send(userId="me", body={"raw": raw_message})
                .execute()
            )
            log_info(
                f"Daily Briefing Email Sent via Gmail API to {recipient} (ID: {send_result.get('id')})"
            )
            return True
        except Exception as exc:
            log_warning(
                f"Failed to send briefing email via Gmail API: {exc}. Falling back to Mock Mode."
            )

    mock_dir = PROJECT_ROOT / "data"
    mock_dir.mkdir(exist_ok=True)
    mock_file = mock_dir / "mock_emails_sent.json"

    sent_emails = []
    if mock_file.exists():
        try:
            with open(mock_file, "r", encoding="utf-8") as f:
                sent_emails = json.load(f)
        except Exception:
            sent_emails = []

    sent_emails.append(
        {
            "email_id": f"mock_briefing_{int(datetime.now().timestamp())}",
            "to": recipient,
            "subject": subject,
            "body_preview": f"HTML briefing ({len(html)} bytes)",
            "sent_at": datetime.now().isoformat(),
        }
    )
    with open(mock_file, "w", encoding="utf-8") as f:
        json.dump(sent_emails, f, ensure_ascii=False, indent=2)

    log_info(f"Mock Daily Briefing recorded for recipient {recipient}")
    return True


def generate_html_briefing(
    drafts: list, sdr_name: str, style_description: str
) -> str:
    """
    Create a styled Daily Sales Briefing report in HTML format (High-Contrast Light Theme).
    """
    table_rows = ""
    for idx, item in enumerate(drafts):
        lead = item.get("lead", {})
        priority = item.get("priority", idx + 1)
        score = item.get("score", 0.0)

        table_rows += f"""
        <tr style="border-bottom: 1px solid #e2e8f0;">
            <td style="padding: 12px; font-weight: bold; color: #7c3aed;">#{_esc(priority)}</td>
            <td style="padding: 12px; font-weight: bold; color: #0f172a;">{_esc(lead.get('name'))}</td>
            <td style="padding: 12px; color: #475569;">{_esc(lead.get('company'))}</td>
            <td style="padding: 12px; color: #2563eb; font-weight: bold;">${float(lead.get('deal_value', 0.0) or 0.0):,.2f}</td>
            <td style="padding: 12px;"><span style="background: #e0e7ff; color: #4338ca; padding: 4px 8px; border-radius: 4px; font-size: 12px; font-weight: bold;">{_esc(lead.get('deal_stage'))}</span></td>
            <td style="padding: 12px; font-weight: bold; color: #059669;">{_esc(score)}</td>
        </tr>
        """

    lead_cards = ""
    for idx, item in enumerate(drafts):
        lead = item.get("lead", {})
        priority = item.get("priority", idx + 1)
        score = item.get("score", 0.0)
        email_draft = item.get("email_draft", {})
        research = item.get("research", {})
        calendar_schedule = item.get("calendar_schedule", [])
        search_mode = research.get("search_mode", "auto")

        news_list = "".join(
            [
                f"<li style='margin-bottom: 6px; color: #1e293b;'>{_esc(n)}</li>"
                for n in research.get("recent_news", [])
            ]
        )
        pain_list = "".join(
            [
                f"<li style='margin-bottom: 6px; color: #991b1b;'>{_esc(p)}</li>"
                for p in research.get("pain_points", [])
            ]
        )
        sources_str = ", ".join(_esc(s) for s in research.get("sources", [])) or "N/A"

        schedule_rows = ""
        for ev in calendar_schedule:
            schedule_rows += f"""
            <tr style="border-bottom: 1px solid #e2e8f0;">
                <td style="padding: 8px; font-weight: bold; color: #1e293b;">{_esc(ev.get('title'))}</td>
                <td style="padding: 8px; color: #475569;">{_esc(ev.get('date'))}</td>
                <td style="padding: 8px; font-size: 12px; color: #059669; font-weight: bold;">{_esc(ev.get('mode'))}</td>
            </tr>
            """

        formatted_body = _esc(email_draft.get("body", "")).replace("\n", "<br>")

        lead_cards += f"""
        <div style="background: #ffffff; border-radius: 12px; padding: 24px; margin-bottom: 32px; border: 1px solid #e2e8f0; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05); text-align: left;">
            <div style="border-bottom: 2px solid #f1f5f9; padding-bottom: 16px; margin-bottom: 20px; text-align: left;">
                <div style="font-size: 20px; font-weight: bold; color: #0f172a;">
                    <span style="background: linear-gradient(135deg, #4f46e5, #7c3aed); color: white; padding: 6px 12px; border-radius: 8px; margin-right: 12px; display: inline-block;">Rank #{_esc(priority)}</span>
                    {_esc(lead.get('name'))} <span style="font-weight: normal; color: #475569; font-size: 16px;">@ {_esc(lead.get('company'))}</span>
                </div>
                <div style="font-weight: bold; color: #059669; font-size: 18px; margin-top: 10px;">Win Probability: {_esc(score)}%</div>
            </div>

            <div style="margin-bottom: 20px;">
                <div style="background: #f8fafc; padding: 16px; border-radius: 8px; border: 1px solid #e2e8f0; margin-bottom: 16px; text-align: left;">
                    <h4 style="margin-top: 0; color: #7c3aed; border-bottom: 1px solid #e2e8f0; padding-bottom: 8px;">Deal &amp; Contact Info</h4>
                    <p style="margin: 6px 0; color: #1e293b;"><strong>Contact Email:</strong> {_esc(lead.get('email'))}</p>
                    <p style="margin: 6px 0; color: #1e293b;"><strong>Expected Deal Value:</strong> <span style="color: #2563eb; font-weight: bold;">${float(lead.get('deal_value', 0.0) or 0.0):,.2f}</span></p>
                    <p style="margin: 6px 0; color: #1e293b;"><strong>Deal Stage:</strong> {_esc(lead.get('deal_stage'))}</p>
                    <p style="margin: 6px 0; color: #1e293b;"><strong>Last Contacted:</strong> {_esc(lead.get('last_contact_date'))}</p>
                </div>

                <div style="background: #f8fafc; padding: 16px; border-radius: 8px; border: 1px solid #e2e8f0; text-align: left;">
                    <h4 style="margin-top: 0; color: #7c3aed; border-bottom: 1px solid #e2e8f0; padding-bottom: 8px;">
                        Company Research <span style="font-size: 12px; color: #64748b; font-weight: normal;">(source mode: {_esc(search_mode)})</span>
                    </h4>
                    <p style="margin: 6px 0; color: #059669; font-weight: bold;">Recent Highlights:</p>
                    <ul style="margin: 0; padding-left: 20px; color: #1e293b; font-size: 13px;">
                        {news_list}
                    </ul>
                    <p style="margin: 8px 0 6px 0; color: #ef4444; font-weight: bold;">Challenges (Pain Points):</p>
                    <ul style="margin: 0; padding-left: 20px; color: #991b1b; font-size: 13px;">
                        {pain_list}
                    </ul>
                    <p style="margin: 8px 0 0 0; font-size: 12px; color: #64748b;"><strong>Sources:</strong> {sources_str}</p>
                </div>
            </div>

            <div style="background: #f5f3ff; border-left: 4px solid #7c3aed; padding: 12px 16px; border-radius: 4px; margin-bottom: 20px; color: #5b21b6; font-size: 14px; text-align: left;">
                <strong>Personalization Notes:</strong> {_esc(email_draft.get('personalization_notes'))}
            </div>

            <div style="background: #ffffff; border-radius: 8px; padding: 20px; border: 1px solid #e2e8f0; margin-bottom: 20px; text-align: left;">
                <div style="border-bottom: 1px solid #e2e8f0; padding-bottom: 8px; margin-bottom: 12px;">
                    <div style="font-weight: bold; color: #7c3aed;">Personalized Sales Email Draft</div>
                    <div style="font-size: 12px; color: #475569; margin-top: 4px;">Opening Hook: &ldquo;{_esc(email_draft.get('opening_hook'))}&rdquo;</div>
                </div>
                <div style="margin-bottom: 12px; color: #0f172a;">
                    <strong>Subject:</strong> {_esc(email_draft.get('subject'))}
                </div>
                <div style="color: #0f172a; font-family: monospace; line-height: 1.6; background: #f8fafc; padding: 16px; border-radius: 6px; border: 1px solid #e2e8f0; white-space: pre-wrap;">
                    {formatted_body}
                </div>
            </div>

            <div style="text-align: left;">
                <h4 style="margin-top: 0; margin-bottom: 10px; color: #059669;">Follow-up Schedule (Google Calendar MCP)</h4>
                <table style="width: 100%; border-collapse: collapse; text-align: left; font-size: 13px;">
                    <thead>
                        <tr style="background: #f1f5f9;">
                            <th style="padding: 8px; border-bottom: 2px solid #e2e8f0; color: #475569;">Event Title</th>
                            <th style="padding: 8px; border-bottom: 2px solid #e2e8f0; color: #475569;">Scheduled Date</th>
                            <th style="padding: 8px; border-bottom: 2px solid #e2e8f0; color: #475569;">System Status</th>
                        </tr>
                    </thead>
                    <tbody>
                        {schedule_rows}
                    </tbody>
                </table>
            </div>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>DealPilot Daily Briefing Dashboard</title>
    <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;600;700&display=swap" rel="stylesheet">
</head>
<body style="font-family: 'Outfit', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background-color: #f8fafc; color: #0f172a; margin: 0; padding: 40px 20px; line-height: 1.5;">
    <div style="max-width: 900px; margin: 0 auto;">
        <header style="text-align: center; margin-bottom: 40px; background: linear-gradient(135deg, #4f46e5, #7c3aed); padding: 30px; border-radius: 16px; border: 1px solid #e2e8f0; color: white; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05);">
            <h1 style="margin: 0; font-size: 32px; color: #ffffff; font-weight: 700;">DealPilot Daily Sales Briefing Report</h1>
            <div style="color: #e0e7ff; margin-top: 8px; font-size: 16px;">Daily prioritized leads, live company research, and custom personalized email drafts.</div>
            <div style="margin-top: 15px; font-size: 14px; color: #ffffff; opacity: 0.95;">
                <strong>Sales Representative (SDR):</strong> {_esc(sdr_name)} | <strong>Writing Persona Style:</strong> {_esc(style_description)}
            </div>
        </header>

        <div style="background-color: #ffffff; border-radius: 12px; padding: 24px; margin-bottom: 40px; border: 1px solid #e2e8f0; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05);">
            <h2 style="margin-top: 0; font-size: 20px; color: #4f46e5; border-bottom: 2px solid #f1f5f9; padding-bottom: 8px; margin-bottom: 16px;">Top Prioritized Deals for Today</h2>
            <table style="width: 100%; border-collapse: collapse; text-align: left;">
                <thead>
                    <tr style="border-bottom: 2px solid #e2e8f0;">
                        <th style="padding: 12px; color: #475569;">Rank</th>
                        <th style="padding: 12px; color: #475569;">Contact</th>
                        <th style="padding: 12px; color: #475569;">Company</th>
                        <th style="padding: 12px; color: #475569;">Deal Value</th>
                        <th style="padding: 12px; color: #475569;">Stage</th>
                        <th style="padding: 12px; color: #475569;">Score</th>
                    </tr>
                </thead>
                <tbody>
                    {table_rows}
                </tbody>
            </table>
        </div>

        <h2 style="color: #0f172a; font-size: 24px; margin-bottom: 20px; border-bottom: 2px solid #e2e8f0; padding-bottom: 8px;">Detailed Analysis &amp; Email Drafts</h2>
        {lead_cards}

        <footer style="text-align: center; margin-top: 60px; color: #64748b; font-size: 12px; border-top: 1px solid #e2e8f0; padding-top: 20px;">
            Powered by DealPilot Multi-Agent CRM Orchestration Suite (Google ADK + FastMCP)
        </footer>
    </div>
</body>
</html>
"""
