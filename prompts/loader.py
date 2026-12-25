"""
Versioned Prompt Loader with SHA-256 hashing and in-memory caching.
Reads prompt templates from `prompts/*.txt`, extracting optional `# version: <ver>` headers.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

PROMPTS_DIR = Path(__file__).resolve().parent
_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_VERSION_HEADER_RE = re.compile(r"^#\s*version\s*:\s*(.+?)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class PromptTemplate:
    """Immutable loaded prompt template with version and content digest metadata."""

    name: str
    version: str
    sha256: str
    content: str


def _normalize_prompt_name(name: str) -> str:
    cleaned = name.strip()
    if cleaned.endswith(".txt"):
        cleaned = cleaned[:-4]
    if not _NAME_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid prompt template name {name!r}; expected alphanumeric, '_' or '-'."
        )
    return cleaned


def _parse_version_and_content(raw_text: str) -> tuple[str, str]:
    lines = raw_text.splitlines()
    version = "unversioned"
    start_idx = 0

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            if start_idx == idx:
                start_idx = idx + 1
            continue
        match = _VERSION_HEADER_RE.match(stripped)
        if match and idx == start_idx:
            version = match.group(1).strip() or "unversioned"
            start_idx = idx + 1
            continue
        break

    while start_idx < len(lines) and not lines[start_idx].strip():
        start_idx += 1

    content = "\n".join(lines[start_idx:]).strip()
    return version, content


@lru_cache(maxsize=32)
def load_prompt(name: str) -> PromptTemplate:
    """
    Load and cache a versioned prompt template from the `prompts/` directory.

    Args:
        name: Prompt basename with or without `.txt` suffix (e.g., `writer_agent_prompt`).

    Returns:
        PromptTemplate with `name`, `version`, `sha256`, and cleaned `content`.
    """
    normalized = _normalize_prompt_name(name)
    resolved = (PROMPTS_DIR / f"{normalized}.txt").resolve()
    if not resolved.is_relative_to(PROMPTS_DIR.resolve()):
        raise ValueError(f"Prompt path escapes prompts directory: {name!r}")
    if not resolved.is_file():
        raise FileNotFoundError(f"Prompt template not found: {resolved}")

    raw_text = resolved.read_text(encoding="utf-8")
    digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    version, content = _parse_version_and_content(raw_text)
    if not content:
        raise ValueError(f"Prompt template {normalized!r} has empty content.")

    return PromptTemplate(
        name=normalized,
        version=version,
        sha256=digest,
        content=content,
    )


def clear_prompt_cache() -> None:
    """Clear the cached prompt templates (useful for tests and hot-reload)."""
    load_prompt.cache_clear()


__all__ = ["PROMPTS_DIR", "PromptTemplate", "load_prompt", "clear_prompt_cache"]
