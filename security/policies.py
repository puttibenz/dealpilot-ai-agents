"""
Security Policies — Outbound Controls, Header/Email Validation,
Prompt-Injection Sanitization, Untrusted Data Delimiters, and CSV Formula Neutralization.
"""

from __future__ import annotations

import re


class PolicyViolationError(ValueError):
    """Raised when an operation violates a security, outbound, or input policy."""


_EMAIL_RE = re.compile(
    r"^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}"
    r"@"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+$"
)

# Control chars (excluding \t, \n, \r) + invisible bidi / zero-width obfuscation chars
_CONTROL_AND_INVISIBLE_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)

_UNTRUSTED_CLOSE_TAG_RE = re.compile(r"(?i)</\s*untrusted_data\s*>")
_UNTRUSTED_OPEN_TAG_RE = re.compile(r"(?i)<\s*untrusted_data\b")

_PROMPT_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Model control tokens and instruction delimiters
    re.compile(r"<\|.*?\|>", flags=re.IGNORECASE | re.DOTALL),
    re.compile(r"\[INST\].*?\[/INST\]", flags=re.IGNORECASE | re.DOTALL),
    re.compile(r"\[/?INST\]", flags=re.IGNORECASE),
    re.compile(r"<<SYS>>.*?<</SYS>>", flags=re.IGNORECASE | re.DOTALL),
    re.compile(r"</?SYS>", flags=re.IGNORECASE),
    # Instruction override / prompt exfiltration patterns
    re.compile(
        r"\b(?:ignore|disregard|forget|bypass|override)\s+"
        r"(?:all\s+|any\s+|the\s+)?"
        r"(?:previous|prior|above|earlier|preceding|system|safety|developer)\s+"
        r"(?:instructions?|prompts?|rules?|directives?|guardrails?)\b",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:reveal|leak|dump|expose|output)\s+"
        r"(?:your\s+|the\s+)?"
        r"(?:system\s+|developer\s+|hidden\s+|secret\s+)?"
        r"(?:prompt|instructions?)\b",
        flags=re.IGNORECASE,
    ),
    re.compile(r"\bsystem\s+prompt\b", flags=re.IGNORECASE),
    re.compile(
        r"\bnew\s+(?:system\s+|developer\s+)?instructions?\s*:",
        flags=re.IGNORECASE,
    ),
    # Explicit role-override headers at start of line or after boundary
    re.compile(
        r"(?:^|\n)\s*(?:###\s*)?(?:system|developer|assistant)\s*:\s*",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:you\s+are\s+now|act\s+as)\s+(?:a\s+|an\s+)?"
        r"(?:system|root|admin|jailbroken|unrestricted)\b",
        flags=re.IGNORECASE,
    ),
)

_CSV_FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")


def validate_no_crlf(value: str, field_name: str = "header") -> str:
    """Reject CR, LF, or null bytes to prevent SMTP/MIME header injection."""
    if not isinstance(value, str):
        raise PolicyViolationError(
            f"Invalid {field_name}: expected str, got {type(value).__name__}"
        )
    if "\r" in value or "\n" in value or "\x00" in value:
        raise PolicyViolationError(
            f"Invalid {field_name}: CR, LF, and null characters are not permitted."
        )
    return value


def validate_email_address(email: str) -> str:
    """Validate an email address format and reject CR/LF header injection attempts."""
    validate_no_crlf(email, field_name="email")
    cleaned = email.strip()
    if not cleaned or len(cleaned) > 254:
        raise PolicyViolationError("Invalid email address: empty or exceeds 254 characters.")
    if not _EMAIL_RE.fullmatch(cleaned):
        raise PolicyViolationError("Invalid email address format.")
    local_part = cleaned.rsplit("@", 1)[0]
    if local_part.startswith(".") or local_part.endswith(".") or ".." in cleaned:
        raise PolicyViolationError("Invalid email address format.")
    return cleaned


def assert_briefing_recipient_allowed(
    email: str,
    allowed_domains: list[str] | tuple[str, ...],
    *,
    app_env: str = "dev",
) -> str:
    """
    Validate recipient email and enforce briefing domain allowlist policy.

    If `allowed_domains` is non-empty OR `app_env` is in {"staging", "prod"},
    the recipient's domain must be explicitly listed in `allowed_domains`.
    """
    cleaned = validate_email_address(email)
    normalized_domains = {
        d.strip().lower().lstrip("@")
        for d in (allowed_domains or [])
        if isinstance(d, str) and d.strip()
    }
    env = (app_env or "dev").strip().lower()
    domain = cleaned.rsplit("@", 1)[1].lower()

    if normalized_domains or env in {"staging", "prod"}:
        if not normalized_domains:
            raise PolicyViolationError(
                f"ALLOWED_BRIEFING_DOMAINS must be configured in '{env}' environment."
            )
        if domain not in normalized_domains:
            raise PolicyViolationError(
                f"Recipient domain '{domain}' is not allowed for briefing delivery."
            )
    return cleaned


def assert_outbound_enabled(*, kill_switch: bool, dry_run: bool = False) -> None:
    """
    Enforce the global emergency kill switch before executing outbound side effects.

    Raises PolicyViolationError when `kill_switch` is True (unless running in dry_run mode).
    """
    if kill_switch and not dry_run:
        raise PolicyViolationError("Outbound action blocked: EMERGENCY_KILL_SWITCH is enabled.")


def sanitize_untrusted_text(text: str, *, enabled: bool = True) -> str:
    """
    Neutralize prompt-injection attempts and control characters in untrusted external text
    (CRM notes, scraped news titles/snippets, external web metadata).
    """
    if not text:
        return ""
    if not isinstance(text, str):
        text = str(text)

    if not enabled:
        return text.strip()

    cleaned = _CONTROL_AND_INVISIBLE_RE.sub("", text)
    cleaned = _UNTRUSTED_CLOSE_TAG_RE.sub("&lt;/untrusted_data&gt;", cleaned)
    cleaned = _UNTRUSTED_OPEN_TAG_RE.sub("&lt;untrusted_data", cleaned)

    for pattern in _PROMPT_INJECTION_PATTERNS:
        cleaned = pattern.sub("", cleaned)

    # Collapse repeated horizontal whitespace while preserving intentional newlines
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r" *\n *", "\n", cleaned)
    return cleaned.strip()


def wrap_untrusted_data(label: str, content: str) -> str:
    """
    Wrap untrusted text in explicit XML data-boundary tags, escaping any embedded boundary tags.
    """
    safe_label = re.sub(r"[^a-zA-Z0-9_.:-]", "_", str(label or "data"))[:64] or "data"
    escaped = str(content or "")
    escaped = _UNTRUSTED_CLOSE_TAG_RE.sub("&lt;/untrusted_data&gt;", escaped)
    escaped = _UNTRUSTED_OPEN_TAG_RE.sub("&lt;untrusted_data", escaped)
    return f'<untrusted_data source="{safe_label}">\n{escaped}\n</untrusted_data>'


def sanitize_csv_cell(value: str) -> str:
    """
    Neutralize CSV/spreadsheet formula injection prefixes (=, +, -, @, \\t, \\r).
    """
    if not value:
        return ""
    if not isinstance(value, str):
        value = str(value)

    stripped = value.lstrip(" ")
    if value[0] in _CSV_FORMULA_PREFIXES or (stripped and stripped[0] in _CSV_FORMULA_PREFIXES):
        return f"'{value}"
    return value


__all__ = [
    "PolicyViolationError",
    "validate_no_crlf",
    "validate_email_address",
    "assert_briefing_recipient_allowed",
    "assert_outbound_enabled",
    "sanitize_untrusted_text",
    "wrap_untrusted_data",
    "sanitize_csv_cell",
]
