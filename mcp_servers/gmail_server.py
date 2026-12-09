"""
Gmail & Daily Briefing FastMCP Server — Exposes HTML briefing generation and Gmail delivery over MCP stdio.
Run via: python -m mcp_servers.gmail_server
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

from mcp_servers.factory import PROJECT_ROOT, create_mcp_server
from tools.calendar_tools import get_google_credentials
from tools.email_tools import (
    generate_html_briefing,
    send_briefing_email,
    send_email_via_gmail,
)

mcp = create_mcp_server(
    name="dealpilot-gmail-mcp",
    instructions="MCP server for generating Daily Sales Briefing HTML reports and sending emails via Gmail API or mock fallback.",
)


def _resolve_project_path(raw_path: str) -> Path:
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate
    return PROJECT_ROOT / candidate


@mcp.tool()
def generate_and_save_briefing(
    leads_data_json: str,
    sdr_name: str,
    style_description: str,
    output_path: str = "data/briefing_sdr001.html",
) -> Dict[str, Any]:
    """
    Generate the styled HTML Daily Sales Briefing and write it directly to disk.

    Args:
        leads_data_json: JSON string containing a list of lead briefing items
            (each item having priority, score, lead, research, email_draft, calendar_schedule).
        sdr_name: Name of the SDR persona.
        style_description: Writing style summary for the SDR.
        output_path: Destination HTML file path (relative to project root or absolute).

    Returns:
        Dictionary with success, html_path, byte_size, and lead_count.
    """
    raw = leads_data_json.strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        raw = "\n".join(lines).strip()

    parsed = json.loads(raw)
    if isinstance(parsed, dict):
        if "items" in parsed and isinstance(parsed["items"], list):
            drafts = parsed["items"]
        elif "leads" in parsed and isinstance(parsed["leads"], list):
            drafts = parsed["leads"]
        else:
            drafts = [parsed]
    elif isinstance(parsed, list):
        drafts = parsed
    else:
        raise ValueError("leads_data_json must decode to a JSON list of briefing items.")

    html_content = generate_html_briefing(drafts, sdr_name, style_description)
    dest_path = _resolve_project_path(output_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_text(html_content, encoding="utf-8")

    return {
        "success": True,
        "html_path": str(dest_path),
        "output_path_arg": output_path,
        "byte_size": len(html_content.encode("utf-8")),
        "lead_count": len(drafts),
    }


@mcp.tool()
def send_briefing_from_file(
    html_path: str, recipient_email: str
) -> Dict[str, Any]:
    """
    Read a generated HTML briefing report from disk and deliver it to the SDR email address.

    Args:
        html_path: Path to the saved HTML briefing file.
        recipient_email: Target SDR email address.

    Returns:
        Dictionary with sent status, recipient, html_path, and delivery mode (real/mock).
    """
    resolved = _resolve_project_path(html_path)
    if not resolved.exists():
        raise FileNotFoundError(f"Briefing HTML file not found: {resolved}")

    html_content = resolved.read_text(encoding="utf-8")
    has_creds = get_google_credentials() is not None
    sent = send_briefing_email(html_content, recipient_email)

    return {
        "sent": bool(sent),
        "recipient": recipient_email,
        "html_path": str(resolved),
        "mode": "real" if has_creds else "mock",
    }


@mcp.tool()
def send_email(to: str, subject: str, body: str) -> Dict[str, Any]:
    """
    Send a plain-text sales outreach email via Gmail API (or local mock fallback).
    """
    has_creds = get_google_credentials() is not None
    sent = send_email_via_gmail(to=to, subject=subject, body=body)
    return {
        "sent": bool(sent),
        "to": to,
        "subject": subject,
        "mode": "real" if has_creds else "mock",
    }


if __name__ == "__main__":
    mcp.run(transport="stdio")
