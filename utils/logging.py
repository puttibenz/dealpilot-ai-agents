"""
Structured Redacting Logging Utility — Stderr-only Logging, PII/Secret Redaction & Correlation Context.
Safe for stdio MCP servers (never writes log output to stdout).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

# Correlation context stored per async task / thread
_LOG_CONTEXT: ContextVar[dict[str, Any] | None] = ContextVar("dealpilot_log_context", default=None)

_DEALPILOT_HANDLER_MARKER = "_dealpilot_managed_handler"

_STANDARD_LOG_RECORD_ATTRS: frozenset[str] = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)

# Secret & PII redaction regexes (ordered from most specific to most general)
_AUTH_BEARER_HEADER_RE = re.compile(r"(?i)\b(Authorization\s*:\s*Bearer\s+)([^\s\"',;]+)")
_STANDALONE_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]{16,})")
_URL_SECRET_PARAM_RE = re.compile(r"(?i)\b(api_key|key|token|secret)=([^&\s\"'<>]+)")
_GOOGLE_API_KEY_RE = re.compile(r"AIza[0-9A-Za-z_-]{20,}")
_TAVILY_API_KEY_RE = re.compile(r"\btvly-[A-Za-z0-9_-]{10,}")
_SK_API_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{10,}")
_HUBSPOT_PAT_RE = re.compile(r"\bpat-[a-z0-9-]+-[a-f0-9-]{20,}", flags=re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")

# 13-19 digit card numbers with optional spaces or hyphens; bounded so UUIDs/timestamps/phones aren't clobbered
_CREDIT_CARD_RE = re.compile(r"(?<![+\dA-Za-z_/-])(?:\d(?:[ -]?\d){12,18})(?![\dA-Za-z_/-])")

# Phone numbers without leading \b so +1-555-123-4567 and (555) 123-4567 redact cleanly
_PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?:"
    r"\+\d{1,3}[-.\s]?(?:\(\d{1,4}\)|\d{2,4})[-.\s]?\d{3,4}[-.\s]?\d{3,4}"
    r"|"
    r"\(\d{2,4}\)[-.\s]?\d{3,4}[-.\s]?\d{4}"
    r"|"
    r"(?:\d{1,3}[-.\s])?\d{3}[-.\s]\d{3}[-.\s]\d{4}"
    r")"
    r"(?![A-Za-z0-9_])"
)


def _is_masking_enabled(*, force: bool = False) -> bool:
    if force:
        return True
    if os.getenv("APP_ENV", "dev").strip().lower() == "prod":
        return True
    return os.getenv("ENABLE_PII_MASKING", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _redact_credit_card(match: re.Match[str]) -> str:
    raw = match.group(0)
    digits = re.sub(r"\D", "", raw)
    if 13 <= len(digits) <= 19:
        return "[REDACTED_CARD]"
    return raw


def redact_sensitive_text(text: str, *, force: bool = False) -> str:
    """
    Redact PII and secrets from text.

    Respects ENABLE_PII_MASKING in non-prod environments, EXCEPT forces masking
    enabled whenever APP_ENV=prod or `force=True`.
    """
    if not text:
        return ""
    if not isinstance(text, str):
        text = str(text)

    if not _is_masking_enabled(force=force):
        return text

    redacted = _AUTH_BEARER_HEADER_RE.sub(r"\1[REDACTED_TOKEN]", text)
    redacted = _STANDALONE_BEARER_RE.sub(r"\1[REDACTED_TOKEN]", redacted)
    redacted = _URL_SECRET_PARAM_RE.sub(r"\1=[REDACTED_SECRET]", redacted)
    redacted = _GOOGLE_API_KEY_RE.sub("[REDACTED_API_KEY]", redacted)
    redacted = _TAVILY_API_KEY_RE.sub("[REDACTED_API_KEY]", redacted)
    redacted = _SK_API_KEY_RE.sub("[REDACTED_API_KEY]", redacted)
    redacted = _HUBSPOT_PAT_RE.sub("[REDACTED_API_KEY]", redacted)
    redacted = _EMAIL_RE.sub("[REDACTED_EMAIL]", redacted)
    redacted = _SSN_RE.sub("[REDACTED_SSN]", redacted)
    redacted = _CREDIT_CARD_RE.sub(_redact_credit_card, redacted)
    redacted = _PHONE_RE.sub("[REDACTED_PHONE]", redacted)
    return redacted


def mask_pii(text: str) -> str:
    """Mask PII and secrets in a log or display string."""
    return redact_sensitive_text(text)


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    return value


def set_log_context(**kwargs: Any) -> None:
    """Set correlation context fields (e.g., run_id, request_id, agent, trace_id)."""
    current = dict(_LOG_CONTEXT.get() or {})
    for key, val in kwargs.items():
        if val is None:
            current.pop(key, None)
        else:
            current[key] = val
    _LOG_CONTEXT.set(current)


def get_log_context() -> dict[str, Any]:
    """Return a copy of the current correlation logging context."""
    return dict(_LOG_CONTEXT.get() or {})


def clear_log_context() -> None:
    """Reset correlation logging context to empty."""
    _LOG_CONTEXT.set(None)


_EXC_FORMATTER = logging.Formatter()


class RedactingFilter(logging.Filter):
    """
    Logging filter that formats `record.getMessage()` before redacting, closing the
    `*args` formatting bypass, and redacts `exc_info`/`exc_text`, `stack_info`,
    and structured `extra` fields.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)

        record.msg = redact_sensitive_text(rendered)
        record.args = ()

        if record.exc_info and not record.exc_text:
            try:
                record.exc_text = _EXC_FORMATTER.formatException(record.exc_info)
            except Exception:
                record.exc_text = None
        if record.exc_text:
            record.exc_text = redact_sensitive_text(record.exc_text)
        if record.stack_info:
            record.stack_info = redact_sensitive_text(str(record.stack_info))

        for key, value in list(record.__dict__.items()):
            if key in _STANDARD_LOG_RECORD_ATTRS or key.startswith("_"):
                continue
            record.__dict__[key] = _redact_value(value)

        return True


class CloudJsonFormatter(logging.Formatter):
    """
    Structured JSON formatter compatible with Google Cloud Logging.
    Emits single-line JSON records to stderr with correlation and trace fields.
    """

    def __init__(self, service_name: str | None = None) -> None:
        super().__init__()
        self._service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        ctx = _LOG_CONTEXT.get() or {}
        message = redact_sensitive_text(record.getMessage())

        service = (
            self._service_name
            or ctx.get("service")
            or os.getenv("K_SERVICE", "").strip()
            or "dealpilot"
        )
        run_id = getattr(record, "run_id", None) or ctx.get("run_id")
        request_id = getattr(record, "request_id", None) or ctx.get("request_id")
        agent = getattr(record, "agent", None) or ctx.get("agent")

        raw_trace = (
            getattr(record, "trace_id", None)
            or getattr(record, "trace", None)
            or ctx.get("trace_id")
            or ctx.get("trace")
            or ""
        )
        gcp_project = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
        if raw_trace and gcp_project and not str(raw_trace).startswith("projects/"):
            trace_field = f"projects/{gcp_project}/traces/{raw_trace}"
        else:
            trace_field = str(raw_trace) if raw_trace else ""

        payload: dict[str, Any] = {
            "severity": record.levelname,
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "message": message,
            "logger": record.name,
            "service": service,
            "run_id": run_id,
            "request_id": request_id,
            "agent": agent,
            "logging.googleapis.com/trace": trace_field,
        }

        if record.exc_info:
            payload["exception"] = redact_sensitive_text(self.formatException(record.exc_info))
        elif record.exc_text:
            payload["exception"] = redact_sensitive_text(record.exc_text)

        if record.stack_info:
            payload["stack_info"] = redact_sensitive_text(self.formatStack(record.stack_info))

        reserved = _STANDARD_LOG_RECORD_ATTRS | {
            "run_id",
            "request_id",
            "agent",
            "trace_id",
            "trace",
            "service",
        }
        for key, value in record.__dict__.items():
            if key in reserved or key.startswith("_"):
                continue
            payload[key] = _redact_value(value)

        return json.dumps(payload, ensure_ascii=False, default=str)


class _ReadableStderrFormatter(logging.Formatter):
    """Human-readable stderr formatter with redaction of formatted exceptions."""

    def format(self, record: logging.LogRecord) -> str:
        ctx = _LOG_CONTEXT.get() or {}
        timestamp = datetime.fromtimestamp(record.created, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        message = redact_sensitive_text(record.getMessage())

        context_parts: list[str] = []
        run_id = getattr(record, "run_id", None) or ctx.get("run_id")
        request_id = getattr(record, "request_id", None) or ctx.get("request_id")
        agent = getattr(record, "agent", None) or ctx.get("agent")
        if run_id:
            context_parts.append(f"run={run_id}")
        if request_id:
            context_parts.append(f"req={request_id}")
        if agent:
            context_parts.append(f"agent={agent}")

        ctx_prefix = f" [{' '.join(context_parts)}]" if context_parts else ""
        line = f"{timestamp} [{record.levelname}] [{record.name}]{ctx_prefix} {message}"

        if record.exc_info:
            exc_rendered = redact_sensitive_text(self.formatException(record.exc_info))
            line = f"{line}\n{exc_rendered}"
        elif record.exc_text:
            line = f"{line}\n{redact_sensitive_text(record.exc_text)}"
        return line


def _ensure_redacting_filter(target: logging.Logger | logging.Handler) -> None:
    if not any(isinstance(f, RedactingFilter) for f in target.filters):
        target.addFilter(RedactingFilter())


def _parse_level(level: str | int | None) -> int:
    if isinstance(level, int):
        return level
    name = (level or os.getenv("LOG_LEVEL", "INFO")).strip().upper()
    return getattr(logging, name, logging.INFO)


def _should_use_json(json_format: bool | None) -> bool:
    if json_format is not None:
        return json_format
    raw = os.getenv("LOG_JSON")
    if raw is not None and raw.strip():
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return os.getenv("APP_ENV", "dev").strip().lower() in {"staging", "prod"}


logger = logging.getLogger("dealpilot")


def configure_logging(
    level: str | int | None = None,
    *,
    json_format: bool | None = None,
) -> logging.Logger:
    """
    Configure the DealPilot logger cleanly to emit redacted logs to sys.stderr.

    Does NOT destructively clear externally attached handlers (such as pytest caplog
    or framework handlers); attaches RedactingFilter idempotently.
    """
    resolved_level = _parse_level(level)
    use_json = _should_use_json(json_format)
    formatter: logging.Formatter = CloudJsonFormatter() if use_json else _ReadableStderrFormatter()

    logger.setLevel(resolved_level)
    logger.propagate = False
    _ensure_redacting_filter(logger)

    managed_handler: logging.Handler | None = None
    for handler in logger.handlers:
        _ensure_redacting_filter(handler)
        if getattr(handler, _DEALPILOT_HANDLER_MARKER, False):
            managed_handler = handler

    if managed_handler is None:
        managed_handler = logging.StreamHandler(sys.stderr)
        setattr(managed_handler, _DEALPILOT_HANDLER_MARKER, True)
        _ensure_redacting_filter(managed_handler)
        logger.addHandler(managed_handler)

    managed_handler.setLevel(resolved_level)
    managed_handler.setFormatter(formatter)

    # Also protect any existing root handlers (e.g. uvicorn/httpx/google.adk) without removing them
    root_logger = logging.getLogger()
    for handler in root_logger.handlers:
        _ensure_redacting_filter(handler)

    return logger


# Initialize default stderr logging cleanly on import
configure_logging()


def log_debug(msg: Any, *args: Any, **kwargs: Any) -> None:
    """Log a DEBUG level message to stderr with automatic PII & secret redaction."""
    logger.debug(msg, *args, **kwargs)


def log_info(msg: Any, *args: Any, **kwargs: Any) -> None:
    """Log an INFO level message to stderr with automatic PII & secret redaction."""
    logger.info(msg, *args, **kwargs)


def log_warning(msg: Any, *args: Any, **kwargs: Any) -> None:
    """Log a WARNING level message to stderr with automatic PII & secret redaction."""
    logger.warning(msg, *args, **kwargs)


def log_error(msg: Any, *args: Any, **kwargs: Any) -> None:
    """Log an ERROR level message to stderr with automatic PII & secret redaction."""
    logger.error(msg, *args, **kwargs)


def log_exception(msg: Any, *args: Any, **kwargs: Any) -> None:
    """Log an ERROR level message with exception traceback to stderr, redacted."""
    logger.exception(msg, *args, **kwargs)


__all__ = [
    "CloudJsonFormatter",
    "RedactingFilter",
    "clear_log_context",
    "configure_logging",
    "get_log_context",
    "log_debug",
    "log_error",
    "log_exception",
    "log_info",
    "log_warning",
    "logger",
    "mask_pii",
    "redact_sensitive_text",
    "set_log_context",
]
