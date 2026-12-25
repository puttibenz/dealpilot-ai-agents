"""
Path Containment & Identifier Validation Helpers.
Prevents path traversal, symlink escapes, and unsafe identifier injection.
"""

from __future__ import annotations

import re
from pathlib import Path


def safe_resolve_path(
    raw_path: str | Path,
    allowed_dir: Path,
    *,
    allowed_suffixes: tuple[str, ...] | None = None,
) -> Path:
    """
    Resolve `raw_path` (including symlinks) and enforce containment within `allowed_dir`.

    Args:
        raw_path: Relative or absolute candidate file path.
        allowed_dir: Directory that the resolved target must remain inside.
        allowed_suffixes: Optional tuple of allowed file extensions (e.g., (".csv", ".html")).

    Returns:
        The fully resolved Path inside `allowed_dir`.

    Raises:
        ValueError: On empty paths, null bytes, directory traversal/symlink escape,
            or disallowed file suffixes.
    """
    if isinstance(raw_path, Path):
        raw_str = str(raw_path)
    elif isinstance(raw_path, str):
        raw_str = raw_path
    else:
        raise ValueError(f"Unsupported path type: {type(raw_path).__name__}")

    if not raw_str or not raw_str.strip():
        raise ValueError("Path must not be empty.")
    if "\x00" in raw_str:
        raise ValueError("Path must not contain null bytes.")

    base = Path(allowed_dir).resolve(strict=False)
    candidate = Path(raw_str)

    if candidate.is_absolute():
        resolved = candidate.resolve(strict=False)
    else:
        resolved = (base / candidate).resolve(strict=False)

    if not resolved.is_relative_to(base):
        raise ValueError(f"Path escapes allowed directory: '{raw_str}' is outside '{base}'.")

    if allowed_suffixes is not None:
        normalized_suffixes = {
            s.lower() if s.startswith(".") else f".{s.lower()}" for s in allowed_suffixes
        }
        if resolved.suffix.lower() not in normalized_suffixes:
            raise ValueError(
                f"Disallowed file suffix '{resolved.suffix}' for path '{raw_str}'; "
                f"allowed: {sorted(normalized_suffixes)}"
            )

    return resolved


def validate_identifier(
    value: str,
    *,
    field_name: str = "identifier",
    pattern: str = r"^[a-zA-Z0-9_-]{1,64}$",
) -> str:
    """
    Validate a safe identifier string against an anchored regex pattern.

    Uses `re.fullmatch` so trailing newlines cannot bypass `$` anchors.
    """
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"Invalid {field_name}: must match pattern {pattern}")
    return value


__all__ = ["safe_resolve_path", "validate_identifier"]
