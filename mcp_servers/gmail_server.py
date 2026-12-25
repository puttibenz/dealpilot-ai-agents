"""
Gmail & Daily Briefing FastMCP Server — Hardened MCP server exposing ONLY HTML briefing
generation and policy-enforced SDR briefing delivery over MCP stdio.
Arbitrary outbound `send_email` is permanently removed to enforce HITL controls.
Run via: python -m mcp_servers.gmail_server
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from mcp.types import ToolAnnotations

from config import get_settings
from mcp_servers.factory import PROJECT_ROOT, create_mcp_server, resolve_data_path
from security.policies import (
    assert_briefing_recipient_allowed,
    assert_outbound_enabled,
)
from tools.email_tools import generate_html_briefing, send_briefing_email

mcp = create_mcp_server(
    name="dealpilot-gmail-mcp",
    instructions=(
        "Hardened MCP server for generating path-contained Daily Sales Briefing HTML reports "
        "and delivering briefings to allowlisted SDR recipients."
    ),
)


def _atomic_write_text(dest_path: Path, content: str) -> None:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dest_path.parent),
        prefix=f".{dest_path.name}_",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, dest_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _generate_and_save_sync(
    leads_data_json: str,
    sdr_name: str,
    style_description: str,
    output_path: str,
) -> dict[str, Any]:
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

    dest_path = resolve_data_path(
        output_path,
        allowed_dir=PROJECT_ROOT / "data",
        allowed_suffixes=(".html",),
    )
    html_content = generate_html_briefing(drafts, sdr_name, style_description)
    _atomic_write_text(dest_path, html_content)

    return {
        "success": True,
        "html_path": str(dest_path),
        "output_path_arg": output_path,
        "byte_size": len(html_content.encode("utf-8")),
        "lead_count": len(drafts),
    }


def _send_briefing_from_file_sync(
    html_path: str,
    recipient_email: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    settings = get_settings(load_env=True, use_cache=False)
    resolved = resolve_data_path(
        html_path,
        allowed_dir=PROJECT_ROOT / "data",
        allowed_suffixes=(".html",),
    )
    if not resolved.is_file():
        raise FileNotFoundError(f"Briefing HTML file not found: {resolved}")

    validated_recipient = assert_briefing_recipient_allowed(
        recipient_email,
        settings.allowed_briefing_domains,
        app_env=settings.app_env,
    )
    assert_outbound_enabled(
        kill_switch=settings.emergency_kill_switch,
        dry_run=dry_run,
    )

    html_content = resolved.read_text(encoding="utf-8")
    delivery = send_briefing_email(
        html_content,
        validated_recipient,
        integration_mode=settings.integration_mode,
        dry_run=dry_run,
        allowed_domains=settings.allowed_briefing_domains,
    )
    return {
        "sent": delivery.sent,
        "recipient": delivery.recipient,
        "html_path": str(resolved),
        "mode": delivery.mode,
        "message_id": delivery.message_id,
    }


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True))
async def generate_and_save_briefing(
    leads_data_json: str,
    sdr_name: str,
    style_description: str,
    output_path: str = "data/briefing_sdr001.html",
) -> dict[str, Any]:
    """
    Generate the autoescaped HTML Daily Sales Briefing and atomically save it inside `data/`.

    Args:
        leads_data_json: JSON string containing a list of lead briefing items.
        sdr_name: Name of the SDR persona.
        style_description: Writing style summary for the SDR.
        output_path: Destination `.html` file path contained within `data/`.

    Returns:
        Dictionary with success, html_path, byte_size, and lead_count.
    """
    return await asyncio.to_thread(
        _generate_and_save_sync,
        leads_data_json,
        sdr_name,
        style_description,
        output_path,
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=True))
async def send_briefing_from_file(
    html_path: str,
    recipient_email: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Read a generated HTML briefing inside `data/` and deliver it to an allowlisted SDR recipient.

    Args:
        html_path: Path to the saved `.html` briefing file inside `data/`.
        recipient_email: Target SDR email address (subject to ALLOWED_BRIEFING_DOMAINS).
        dry_run: If True, validates policy without transmitting an email.

    Returns:
        Dictionary with exact sent status, mode, recipient, message_id, and html_path.
    """
    return await asyncio.to_thread(
        _send_briefing_from_file_sync,
        html_path,
        recipient_email,
        dry_run=dry_run,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
