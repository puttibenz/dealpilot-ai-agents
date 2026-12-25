"""
Email Tools — Jinja2 Autoescaped HTML Briefing Renderer & Deduplicated Gmail API Sender.
Enforces email/header validation, domain allowlisting, emergency kill switch, dry-run mode,
least-privilege Gmail OAuth scopes, fail-closed live mode, and atomic mock log persistence.
All logging writes strictly to stderr for MCP stdio safety.
"""

from __future__ import annotations

import base64
import json
import math
import os
import tempfile
import threading
import uuid
from datetime import UTC, datetime
from email.header import Header
from email.mime.text import MIMEText
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from jinja2 import Environment, FileSystemLoader, select_autoescape
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from config import PROJECT_ROOT, get_settings
from models.schemas import EmailDeliveryResult, IntegrationError
from security.policies import (
    assert_briefing_recipient_allowed,
    assert_outbound_enabled,
    validate_email_address,
    validate_no_crlf,
)
from tools.calendar_tools import GMAIL_SCOPES, get_google_credentials
from utils.logging import log_info, log_warning

_TEMPLATES_DIR = PROJECT_ROOT / "ui" / "templates"
_JINJA_ENV = Environment(
    loader=FileSystemLoader(str(_TEMPLATES_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
)
_DEFAULT_API_TIMEOUT_SECONDS = 15.0
_MOCK_EMAIL_LOCK = threading.Lock()


def _load_runtime_settings() -> Any:
    try:
        return get_settings(load_env=True, use_cache=False)
    except TypeError:
        return get_settings()
    except ValueError:
        raw_domains = os.getenv("ALLOWED_BRIEFING_DOMAINS", "")
        domains = [d.strip().lower().lstrip("@") for d in raw_domains.split(",") if d.strip()]
        return SimpleNamespace(
            app_env=os.getenv("APP_ENV", "dev").strip().lower(),
            integration_mode=os.getenv("INTEGRATION_MODE", "auto").strip().lower(),
            emergency_kill_switch=os.getenv("EMERGENCY_KILL_SWITCH", "false").strip().lower()
            in {"1", "true", "yes", "on"},
            allowed_briefing_domains=domains,
        )


def _resolve_integration_mode(
    integration_mode: str | None = None, settings: Any | None = None
) -> str:
    candidate = integration_mode
    if candidate is None:
        candidate = getattr(settings, "integration_mode", None) or os.getenv(
            "INTEGRATION_MODE", "auto"
        )
    mode = str(candidate).strip().lower()
    if mode in {"auto", "live", "mock"}:
        return mode
    return "auto"


def _is_retryable_google_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status is not None:
        try:
            code = int(status)
            return code == 429 or code >= 500
        except (TypeError, ValueError):
            return False
    return False


def _atomic_write_json(target_path: Path, payload: Any) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target_path.parent), prefix=f".{target_path.name}_", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _parse_deal_value(value: Any) -> float:
    """Safely parse numeric or formatted currency strings (e.g. '$185,000') to float."""
    if isinstance(value, bool) or value is None:
        return 0.0
    if isinstance(value, (int, float)):
        numeric = float(value)
        return 0.0 if (math.isnan(numeric) or math.isinf(numeric)) else numeric
    cleaned = str(value).strip().replace("$", "").replace(",", "").strip()
    if not cleaned:
        return 0.0
    try:
        numeric = float(cleaned)
        return 0.0 if (math.isnan(numeric) or math.isinf(numeric)) else numeric
    except ValueError:
        return 0.0


def _to_plain_dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump"):
        return dict(obj.model_dump(mode="json"))
    return {}


def _build_gmail_service(creds: Any, *, timeout: float) -> Any:
    """Lazy-import googleapiclient and construct a Gmail v1 service client."""
    from googleapiclient.discovery import build

    try:
        import google_auth_httplib2
        import httplib2

        authed_http = google_auth_httplib2.AuthorizedHttp(
            creds, http=httplib2.Http(timeout=timeout)
        )
        return build("gmail", "v1", http=authed_http, cache_discovery=False)
    except Exception:
        return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _send_mime_message(
    *,
    to: str,
    subject: str,
    body: str,
    subtype: Literal["plain", "html"],
    integration_mode: str | None = None,
    dry_run: bool = False,
    allowed_domains: list[str] | tuple[str, ...] | None = None,
    enforce_recipient_policy: bool = False,
    timeout: float = _DEFAULT_API_TIMEOUT_SECONDS,
    mock_log_path: Path | str | None = None,
    token_store: Any = None,
) -> EmailDeliveryResult:
    """
    Internal deduplicated MIME email sender supporting Gmail API, dry-run mode,
    policy enforcement, fail-closed live/prod mode, and atomic mock persistence.
    """
    settings = _load_runtime_settings()
    app_env = str(getattr(settings, "app_env", "dev")).strip().lower()
    mode = _resolve_integration_mode(integration_mode, settings=settings)
    kill_switch = bool(getattr(settings, "emergency_kill_switch", False))

    recipient = validate_email_address(to)
    clean_subject = validate_no_crlf(subject, field_name="subject")

    if enforce_recipient_policy or allowed_domains is not None:
        domains = (
            allowed_domains
            if allowed_domains is not None
            else getattr(settings, "allowed_briefing_domains", [])
        )
        recipient = assert_briefing_recipient_allowed(recipient, domains, app_env=app_env)

    assert_outbound_enabled(kill_switch=kill_switch, dry_run=dry_run)

    if dry_run:
        dry_id = f"dry_run_{uuid.uuid4().hex}"
        log_info("Dry-run email prepared for %s (subject=%s)", recipient, clean_subject)
        return EmailDeliveryResult(
            sent=False,
            recipient=recipient,
            mode="dry_run",
            message_id=dry_id,
        )

    if app_env == "prod" and mode == "mock":
        raise IntegrationError("Mock email delivery is forbidden in production (APP_ENV=prod).")

    strict_live = mode == "live" or app_env == "prod"
    creds = (
        None
        if mode == "mock"
        else get_google_credentials(
            integration_mode=mode,
            scopes=GMAIL_SCOPES,
            token_store=token_store,
        )
    )

    if strict_live and creds is None:
        raise IntegrationError("Google Gmail credentials unavailable under live/production mode.")

    if creds is not None:
        message = MIMEText(body, subtype, "utf-8")
        message["to"] = recipient
        message["subject"] = Header(clean_subject, "utf-8").encode()
        raw_message = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")

        @retry(
            retry=retry_if_exception(_is_retryable_google_error),
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=4.0),
            reraise=True,
        )
        def _execute_send() -> dict[str, Any]:
            service = _build_gmail_service(creds, timeout=timeout)
            sent = (
                service.users()
                .messages()
                .send(userId="me", body={"raw": raw_message})
                .execute(num_retries=0)
            )
            return dict(sent)

        try:
            send_result = _execute_send()
            msg_id = str(send_result.get("id") or "")
            log_info(
                "Email sent via Gmail API: %s to %s (ID: %s)",
                clean_subject,
                recipient,
                msg_id,
            )
            return EmailDeliveryResult(
                sent=True,
                recipient=recipient,
                mode="real",
                message_id=msg_id,
            )
        except Exception as exc:
            if strict_live:
                raise IntegrationError(f"Failed to send email via Gmail API: {exc}") from exc
            log_warning(
                "Failed to send email via Gmail API: %s. Falling back to Mock Mode.",
                exc,
            )

    mock_file = (
        Path(mock_log_path)
        if mock_log_path is not None
        else (PROJECT_ROOT / "data" / "mock_emails_sent.json")
    )
    prefix = "mock_briefing" if subtype == "html" else "mock_email"
    email_id = f"{prefix}_{uuid.uuid4().hex}"

    record: dict[str, Any] = {
        "email_id": email_id,
        "to": recipient,
        "subject": clean_subject,
        "sent_at": datetime.now(UTC).isoformat(),
    }
    if subtype == "html":
        record["body_preview"] = f"HTML briefing ({len(body.encode('utf-8'))} bytes)"
    else:
        record["body"] = body

    with _MOCK_EMAIL_LOCK:
        sent_emails: list[dict[str, Any]] = []
        if mock_file.exists():
            try:
                loaded = json.loads(mock_file.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    sent_emails = loaded
            except Exception:
                sent_emails = []
        sent_emails.append(record)
        _atomic_write_json(mock_file, sent_emails)

    log_info("Mock email logged to %s: %s to %s", mock_file.name, clean_subject, recipient)
    return EmailDeliveryResult(
        sent=True,
        recipient=recipient,
        mode="mock",
        message_id=email_id,
    )


def send_email_via_gmail(
    to: str,
    subject: str,
    body: str,
    integration_mode: str | None = None,
    *,
    dry_run: bool = False,
    mock_log_path: Path | str | None = None,
    token_store: Any = None,
) -> EmailDeliveryResult:
    """
    Send a plain-text email via Gmail API (or atomic mock log in dev/mock mode).
    Returns a typed EmailDeliveryResult.
    """
    return _send_mime_message(
        to=to,
        subject=subject,
        body=body,
        subtype="plain",
        integration_mode=integration_mode,
        dry_run=dry_run,
        enforce_recipient_policy=False,
        mock_log_path=mock_log_path,
        token_store=token_store,
    )


def send_briefing_email(
    html: str,
    recipient: str,
    integration_mode: str | None = None,
    *,
    subject: str = "DealPilot: Daily Sales Briefing Report",
    dry_run: bool = False,
    allowed_domains: list[str] | tuple[str, ...] | None = None,
    mock_log_path: Path | str | None = None,
    token_store: Any = None,
) -> EmailDeliveryResult:
    """
    Send the Daily Sales Briefing HTML report to the SDR via Gmail API (or atomic mock log).
    Enforces recipient domain allowlisting and emergency kill switch policies.
    """
    return _send_mime_message(
        to=recipient,
        subject=subject,
        body=html,
        subtype="html",
        integration_mode=integration_mode,
        dry_run=dry_run,
        allowed_domains=allowed_domains,
        enforce_recipient_policy=True,
        mock_log_path=mock_log_path,
        token_store=token_store,
    )


def generate_html_briefing(drafts: list, sdr_name: str, style_description: str) -> str:
    """
    Render the Daily Sales Briefing HTML report using the autoescaped Jinja2 template
    (`ui/templates/briefing_email.html`).
    """
    normalized_items: list[dict[str, Any]] = []
    for idx, raw_item in enumerate(drafts or []):
        item = _to_plain_dict(raw_item)
        lead = _to_plain_dict(item.get("lead"))
        research = _to_plain_dict(item.get("research"))
        email_draft = _to_plain_dict(item.get("email_draft"))
        raw_schedule = item.get("calendar_schedule") or []
        calendar_schedule = [_to_plain_dict(ev) for ev in raw_schedule]

        deal_value_num = _parse_deal_value(lead.get("deal_value"))
        body_text = str(email_draft.get("body") or "")

        normalized_items.append(
            {
                "priority": item.get("priority", idx + 1),
                "score": item.get("score", 0.0),
                "formatted_deal_value": f"${deal_value_num:,.2f}",
                "lead": {
                    "name": lead.get("name", ""),
                    "company": lead.get("company", ""),
                    "email": lead.get("email", ""),
                    "deal_value": deal_value_num,
                    "deal_stage": lead.get("deal_stage", ""),
                    "last_contact_date": lead.get("last_contact_date", ""),
                },
                "research": {
                    "search_mode": research.get("search_mode", "auto"),
                    "recent_news": list(research.get("recent_news") or []),
                    "pain_points": list(research.get("pain_points") or []),
                    "sources": list(research.get("sources") or []),
                },
                "email_draft": {
                    "subject": email_draft.get("subject", ""),
                    "opening_hook": email_draft.get("opening_hook", ""),
                    "personalization_notes": email_draft.get("personalization_notes", ""),
                    "body": body_text,
                    "body_lines": body_text.splitlines(),
                },
                "calendar_schedule": calendar_schedule,
            }
        )

    template = _JINJA_ENV.get_template("briefing_email.html")
    return template.render(
        sdr_name=sdr_name,
        style_description=style_description,
        items=normalized_items,
    )


__all__ = [
    "generate_html_briefing",
    "send_briefing_email",
    "send_email_via_gmail",
]
