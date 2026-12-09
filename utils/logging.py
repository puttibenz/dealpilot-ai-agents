"""
Logging Utility — Stderr-only Logging & PII Masking
Safe for stdio MCP servers (never writes log output to stdout).
"""

import os
import re
import sys
import logging

# Force logs strictly to stderr so stdout remains clean for MCP JSON-RPC frames.
_stderr_handler = logging.StreamHandler(sys.stderr)
_stderr_handler.setFormatter(
    logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
)

logger = logging.getLogger("dealpilot")
logger.setLevel(logging.INFO)
logger.handlers.clear()
logger.addHandler(_stderr_handler)
logger.propagate = False


def mask_pii(text: str) -> str:
    """
    Mask personally identifiable information (PII) like email addresses and phone numbers in logs.

    Args:
        text: Raw log message.

    Returns:
        Log message with PII masked (unless ENABLE_PII_MASKING=false).
    """
    if not text:
        return ""

    if os.getenv("ENABLE_PII_MASKING", "true").lower() == "false":
        return text

    def replace_email(match: re.Match) -> str:
        email = match.group(0)
        if "@" not in email:
            return "***@***.***"
        local, domain = email.split("@", 1)

        if len(local) > 2:
            masked_local = local[0] + "***" + local[-1]
        else:
            masked_local = "***"

        if "." in domain:
            parts = domain.split(".")
            masked_domain_parts = []
            for part in parts:
                if len(part) > 2:
                    masked_domain_parts.append(part[0] + "***" + part[-1])
                else:
                    masked_domain_parts.append("***")
            masked_domain = ".".join(masked_domain_parts)
        else:
            masked_domain = "***"

        return f"{masked_local}@{masked_domain}"

    email_pattern = r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b"
    text = re.sub(email_pattern, replace_email, text)

    phone_pattern = r"\b(?:\+?\d{1,3}[-.\s]?)?\(?\d{2,4}\)?[-.\s]?\d{3,4}[-.\s]?\d{4}\b"
    text = re.sub(phone_pattern, "***-***-****", text)

    return text


def log_info(msg: str, *args, **kwargs) -> None:
    """Log an INFO level message to stderr with PII masked."""
    logger.info(mask_pii(str(msg)), *args, **kwargs)


def log_warning(msg: str, *args, **kwargs) -> None:
    """Log a WARNING level message to stderr with PII masked."""
    logger.warning(mask_pii(str(msg)), *args, **kwargs)


def log_error(msg: str, *args, **kwargs) -> None:
    """Log an ERROR level message to stderr with PII masked."""
    logger.error(mask_pii(str(msg)), *args, **kwargs)
