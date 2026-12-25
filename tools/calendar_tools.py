"""
Calendar Tools — Least-Privilege Google Calendar API Integration with token refresh
persistence, strict date & timezone validation, weekend rollover, deterministic RFC base32hex
idempotency keys, retries, fail-closed live mode, and atomic mock persistence.
All logging writes strictly to stderr for MCP stdio safety.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from config import PROJECT_ROOT, get_settings
from models.schemas import IntegrationError
from security.policies import assert_outbound_enabled
from utils.logging import log_error, log_info, log_warning

# Split least-privilege OAuth scopes
CALENDAR_SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.send"]

_DATE_STR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BASE32HEX_ALPHABET = "0123456789abcdefghijklmnopqrstuv"
_DEFAULT_API_TIMEOUT_SECONDS = 15.0
_MOCK_CALENDAR_LOCK = threading.Lock()


def _load_runtime_settings() -> Any:
    try:
        return get_settings(load_env=True, use_cache=False)
    except TypeError:
        return get_settings()
    except ValueError:
        return SimpleNamespace(
            app_env=os.getenv("APP_ENV", "dev").strip().lower(),
            integration_mode=os.getenv("INTEGRATION_MODE", "auto").strip().lower(),
            allow_interactive_oauth=os.getenv("ALLOW_INTERACTIVE_OAUTH", "false").strip().lower()
            in {"1", "true", "yes", "on"},
            emergency_kill_switch=os.getenv("EMERGENCY_KILL_SWITCH", "false").strip().lower()
            in {"1", "true", "yes", "on"},
            gmail_credentials_path=os.getenv(
                "GMAIL_CREDENTIALS_PATH", "credentials/client_secret.json"
            ).strip()
            or "credentials/client_secret.json",
            calendar_id=os.getenv("CALENDAR_ID", "primary").strip() or "primary",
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


def _persist_token(
    token_json: str,
    *,
    token_path: Path,
    token_store: Any = None,
) -> None:
    """Persist refreshed or newly issued OAuth token JSON via callback or atomic 0o600 disk write."""
    if token_store is not None:
        if callable(token_store):
            token_store(token_json)
            return
        if hasattr(token_store, "save"):
            token_store.save(token_json)
            return

    token_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(token_path.parent), prefix=".token_", suffix=".tmp")
    try:
        if os.name == "posix":
            os.chmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token_json)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name == "posix":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, token_path)
        if os.name == "posix":
            os.chmod(token_path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(target_path: Path, payload: Any) -> None:
    """Atomically write JSON to disk using tempfile + fsync + os.replace."""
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


def make_calendar_event_id(idempotency_key: str) -> str:
    """
    Convert an idempotency key into a deterministic Google Calendar RFC base32hex eventId
    using strictly lowercase [0-9a-v] characters (length 34, valid for Calendar API 5..1024).
    """
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise ValueError("idempotency_key must be a non-empty string.")
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).digest()
    num = int.from_bytes(digest[:20], "big")
    chars = []
    for _ in range(32):
        chars.append(_BASE32HEX_ALPHABET[num & 0x1F])
        num >>= 5
    chars.reverse()
    return "dp" + "".join(chars)


def _next_business_day(target_date: date) -> date:
    """Roll Saturday -> Monday (+2d) and Sunday -> Monday (+1d)."""
    weekday = target_date.weekday()
    if weekday == 5:
        return target_date + timedelta(days=2)
    if weekday == 6:
        return target_date + timedelta(days=1)
    return target_date


def _parse_strict_date(date_str: str) -> date:
    if not isinstance(date_str, str) or not _DATE_STR_RE.fullmatch(date_str.strip()):
        raise ValueError(f"Invalid date_str {date_str!r}: expected strict YYYY-MM-DD format.")
    return datetime.strptime(date_str.strip(), "%Y-%m-%d").date()


def _validate_timezone(tz_name: str) -> ZoneInfo:
    cleaned = (tz_name or "Asia/Bangkok").strip()
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"Invalid IANA timezone: {tz_name!r}") from exc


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


def _is_conflict_error(exc: BaseException) -> bool:
    status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        return status is not None and int(status) == 409
    except (TypeError, ValueError):
        return False


def _build_google_service(service_name: str, version: str, creds: Any, *, timeout: float) -> Any:
    """Lazy-import googleapiclient and build a service client with an explicit HTTP timeout."""
    from googleapiclient.discovery import build

    try:
        import google_auth_httplib2
        import httplib2

        authed_http = google_auth_httplib2.AuthorizedHttp(
            creds, http=httplib2.Http(timeout=timeout)
        )
        return build(service_name, version, http=authed_http, cache_discovery=False)
    except Exception:
        return build(service_name, version, credentials=creds, cache_discovery=False)


def get_google_credentials(
    integration_mode: str | None = None,
    *,
    scopes: list[str] | None = None,
    token_path: Path | str | None = None,
    token_store: Any = None,
) -> Any | None:
    """
    Load or refresh least-privilege OAuth credentials for Google APIs.

    - Uses `CALENDAR_SCOPES` by default (pass `GMAIL_SCOPES` for Gmail calls).
    - Reads client secret path strictly from `get_settings().gmail_credentials_path` (no rglob).
    - Persists refreshed tokens back to disk (0o600 on POSIX) or to an injected `token_store`.
    - Under INTEGRATION_MODE=live (or APP_ENV=prod): raises IntegrationError when credentials
      are missing, invalid, or cannot be refreshed.
    - Returns None immediately when INTEGRATION_MODE=mock (in non-prod).
    """
    settings = _load_runtime_settings()
    app_env = str(getattr(settings, "app_env", "dev")).strip().lower()
    mode = _resolve_integration_mode(integration_mode, settings=settings)

    if app_env == "prod" and mode == "mock":
        raise IntegrationError("Mock Google integration is forbidden in production (APP_ENV=prod).")

    if mode == "mock":
        log_info("INTEGRATION_MODE=mock active; skipping Google OAuth.")
        return None

    strict_live = mode == "live" or app_env == "prod"
    effective_scopes = list(scopes) if scopes is not None else list(CALENDAR_SCOPES)

    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
    except ImportError as exc:
        if strict_live:
            raise IntegrationError(
                "Google auth libraries are not installed for live mode."
            ) from exc
        log_warning("Google auth libraries unavailable; falling back to mock mode.")
        return None

    resolved_token_path = (
        Path(token_path) if token_path is not None else (PROJECT_ROOT / "token.json")
    )

    creds: Any = None
    if token_store is not None and hasattr(token_store, "load"):
        try:
            loaded_json = token_store.load()
            if loaded_json:
                info = json.loads(loaded_json) if isinstance(loaded_json, str) else loaded_json
                creds = Credentials.from_authorized_user_info(info, effective_scopes)
        except Exception as exc:
            log_warning("Failed to load OAuth token from token_store: %s", exc)
    elif resolved_token_path.exists():
        try:
            creds = Credentials.from_authorized_user_file(
                str(resolved_token_path), effective_scopes
            )
        except Exception as exc:
            log_warning("Failed to load OAuth token file: %s", exc)

    if creds and not creds.valid:
        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                _persist_token(
                    creds.to_json(),
                    token_path=resolved_token_path,
                    token_store=token_store,
                )
            except Exception as exc:
                if strict_live:
                    raise IntegrationError(
                        f"Failed to refresh Google OAuth credentials: {exc}"
                    ) from exc
                log_warning("Refresh token expired or failed: %s", exc)
                creds = None
        else:
            creds = None

    if creds and creds.valid:
        return creds

    allow_interactive = bool(getattr(settings, "allow_interactive_oauth", False))
    if not allow_interactive or app_env == "prod":
        if strict_live:
            raise IntegrationError(
                "Valid Google OAuth credentials are unavailable and interactive OAuth is disabled."
            )
        log_warning("No valid OAuth token and ALLOW_INTERACTIVE_OAUTH=false; using Mock Mode.")
        return None

    raw_cred_path = str(
        getattr(settings, "gmail_credentials_path", "credentials/client_secret.json")
    ).strip()
    client_secret_path = Path(raw_cred_path)
    if not client_secret_path.is_absolute():
        client_secret_path = PROJECT_ROOT / client_secret_path

    if not client_secret_path.exists():
        if strict_live:
            raise IntegrationError(
                f"Configured Google OAuth client secret not found at '{client_secret_path}'."
            )
        log_warning(
            "Configured client_secret.json not found at '%s'. Operating in local Mock Mode.",
            client_secret_path,
        )
        return None

    try:
        from google_auth_oauthlib.flow import InstalledAppFlow

        flow = InstalledAppFlow.from_client_secrets_file(str(client_secret_path), effective_scopes)
        creds = flow.run_local_server(port=0)
        _persist_token(
            creds.to_json(),
            token_path=resolved_token_path,
            token_store=token_store,
        )
        return creds
    except Exception as exc:
        if strict_live:
            raise IntegrationError(f"Interactive Google OAuth failed: {exc}") from exc
        log_error("Failed to authorize OAuth: %s", exc)
        return None


def create_followup_event(
    lead_name: str,
    event_title: str,
    date_str: str,
    notes: str,
    integration_mode: str | None = None,
    *,
    sdr_timezone: str = "Asia/Bangkok",
    skip_weekends: bool = True,
    idempotency_key: str | None = None,
    dry_run: bool = False,
    timeout: float = _DEFAULT_API_TIMEOUT_SECONDS,
    mock_log_path: Path | str | None = None,
    token_store: Any = None,
) -> dict:
    """
    Create a follow-up event in Google Calendar or atomically log to local mock JSON.

    - Strictly validates `date_str` (YYYY-MM-DD) and raises ValueError on malformed dates.
    - Validates `sdr_timezone` (IANA name, default "Asia/Bangkok").
    - Rolls Saturday/Sunday dates forward to Monday when `skip_weekends=True`.
    - Derives deterministic RFC base32hex Calendar `eventId` when `idempotency_key` is provided.
    - Fails closed under INTEGRATION_MODE=live or APP_ENV=prod (raises IntegrationError).
    """
    settings = _load_runtime_settings()
    app_env = str(getattr(settings, "app_env", "dev")).strip().lower()
    mode = _resolve_integration_mode(integration_mode, settings=settings)
    kill_switch = bool(getattr(settings, "emergency_kill_switch", False))

    assert_outbound_enabled(kill_switch=kill_switch, dry_run=dry_run)

    parsed_date = _parse_strict_date(date_str)
    if skip_weekends:
        parsed_date = _next_business_day(parsed_date)
    final_date_str = parsed_date.strftime("%Y-%m-%d")

    _validate_timezone(sdr_timezone)
    start_time = f"{final_date_str}T09:00:00"
    end_time = f"{final_date_str}T09:30:00"

    deterministic_event_id = make_calendar_event_id(idempotency_key) if idempotency_key else None

    if dry_run:
        return {
            "success": True,
            "event_id": deterministic_event_id or f"dry_run_{uuid.uuid4().hex}",
            "link": "",
            "title": event_title,
            "date": final_date_str,
            "timezone": sdr_timezone,
            "mode": "dry_run",
        }

    if app_env == "prod" and mode == "mock":
        raise IntegrationError(
            "Mock calendar scheduling is forbidden in production (APP_ENV=prod)."
        )

    strict_live = mode == "live" or app_env == "prod"
    creds = (
        None
        if mode == "mock"
        else get_google_credentials(
            integration_mode=mode,
            scopes=CALENDAR_SCOPES,
            token_store=token_store,
        )
    )

    if strict_live and creds is None:
        raise IntegrationError(
            "Google Calendar credentials unavailable under live/production mode."
        )

    if creds is not None:
        calendar_id = str(getattr(settings, "calendar_id", "primary") or "primary").strip()
        event_body: dict[str, Any] = {
            "summary": event_title,
            "description": (f"DealPilot Auto-scheduled follow-up for {lead_name}.\nNotes: {notes}"),
            "start": {"dateTime": start_time, "timeZone": sdr_timezone},
            "end": {"dateTime": end_time, "timeZone": sdr_timezone},
            "reminders": {
                "useDefault": False,
                "overrides": [{"method": "popup", "minutes": 30}],
            },
        }
        if deterministic_event_id:
            event_body["id"] = deterministic_event_id

        @retry(
            retry=retry_if_exception(_is_retryable_google_error),
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=4.0),
            reraise=True,
        )
        def _insert_event() -> dict[str, Any]:
            service = _build_google_service("calendar", "v3", creds, timeout=timeout)
            try:
                created = (
                    service.events()
                    .insert(calendarId=calendar_id, body=event_body)
                    .execute(num_retries=0)
                )
                return dict(created)
            except Exception as exc:
                if deterministic_event_id and _is_conflict_error(exc):
                    existing = (
                        service.events()
                        .get(calendarId=calendar_id, eventId=deterministic_event_id)
                        .execute(num_retries=0)
                    )
                    return dict(existing)
                raise

        try:
            event = _insert_event()
            log_info(
                "Google Calendar Event Created: %s (%s)",
                event.get("summary"),
                final_date_str,
            )
            return {
                "success": True,
                "event_id": event.get("id") or deterministic_event_id or "",
                "link": event.get("htmlLink") or "",
                "title": event_title,
                "date": final_date_str,
                "timezone": sdr_timezone,
                "mode": "real",
            }
        except Exception as exc:
            if strict_live:
                raise IntegrationError(f"Google Calendar API call failed: {exc}") from exc
            log_warning(
                "Failed to call Google Calendar API: %s. Falling back to Mock Mode.",
                exc,
            )

    mock_file = (
        Path(mock_log_path)
        if mock_log_path is not None
        else (PROJECT_ROOT / "data" / "mock_calendar.json")
    )

    event_id = deterministic_event_id or f"mock_{uuid.uuid4().hex}"
    with _MOCK_CALENDAR_LOCK:
        calendar_events: list[dict[str, Any]] = []
        if mock_file.exists():
            try:
                loaded = json.loads(mock_file.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    calendar_events = loaded
            except Exception:
                calendar_events = []

        # Idempotent deduplication in mock log when idempotency_key is supplied
        if deterministic_event_id:
            for existing in calendar_events:
                if existing.get("event_id") == deterministic_event_id:
                    return {
                        "success": True,
                        "event_id": existing["event_id"],
                        "link": "https://calendar.google.com/mock-preview",
                        "title": existing.get("title", event_title),
                        "date": str(existing.get("start_time", final_date_str))[:10],
                        "timezone": existing.get("timezone", sdr_timezone),
                        "mode": "mock",
                    }

        mock_event = {
            "event_id": event_id,
            "title": event_title,
            "lead_name": lead_name,
            "start_time": start_time,
            "end_time": end_time,
            "timezone": sdr_timezone,
            "notes": notes,
            "created_at": datetime.now(UTC).isoformat(),
        }
        calendar_events.append(mock_event)
        _atomic_write_json(mock_file, calendar_events)

    log_info("Mock Calendar Event Saved: %s on %s", event_title, final_date_str)
    return {
        "success": True,
        "event_id": event_id,
        "link": "https://calendar.google.com/mock-preview",
        "title": event_title,
        "date": final_date_str,
        "timezone": sdr_timezone,
        "mode": "mock",
    }


def create_followup_schedule(
    lead_name: str,
    email_subject: str,
    deal_value: float,
    integration_mode: str | None = None,
    *,
    sdr_timezone: str = "Asia/Bangkok",
    ref_date: date | datetime | None = None,
    idempotency_prefix: str | None = None,
    dry_run: bool = False,
    mock_log_path: Path | str | None = None,
    token_store: Any = None,
) -> list[dict]:
    """
    Create a 4-step follow-up sequence (Day 0, Day 3, Day 7, Day 14) in the SDR's timezone,
    automatically rolling weekend dates forward to Monday.
    """
    tz = _validate_timezone(sdr_timezone)
    if ref_date is None:
        base_date = datetime.now(tz).date()
    elif isinstance(ref_date, datetime):
        base_date = ref_date.astimezone(tz).date() if ref_date.tzinfo else ref_date.date()
    else:
        base_date = ref_date

    schedule_events: list[dict] = []
    intervals = [
        (
            0,
            f"Send introductory proposal email: {lead_name}",
            f"Send first email with subject '{email_subject}' for deal value ${float(deal_value):,.2f}",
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
        target_date = _next_business_day(base_date + timedelta(days=days))
        date_str = target_date.strftime("%Y-%m-%d")
        idem_key = f"{idempotency_prefix}:day_{days}" if idempotency_prefix else None
        event_result = create_followup_event(
            lead_name=lead_name,
            event_title=title,
            date_str=date_str,
            notes=notes,
            integration_mode=integration_mode,
            sdr_timezone=sdr_timezone,
            skip_weekends=True,
            idempotency_key=idem_key,
            dry_run=dry_run,
            mock_log_path=mock_log_path,
            token_store=token_store,
        )
        schedule_events.append(event_result)

    return schedule_events


__all__ = [
    "CALENDAR_SCOPES",
    "GMAIL_SCOPES",
    "PROJECT_ROOT",
    "create_followup_event",
    "create_followup_schedule",
    "get_google_credentials",
    "make_calendar_event_id",
]
