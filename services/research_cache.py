"""
Database-Backed TTL Company Research Cache.
Avoids redundant external search API calls and accelerates repeat briefings.
"""

from __future__ import annotations

from datetime import timedelta

from pydantic import ValidationError
from sqlalchemy.orm import Session

from config import get_settings
from db.models import CompanyResearchCache, utcnow
from db.session import session_scope
from models.schemas import CompanyResearch
from utils.logging import log_warning


def normalize_company_key(company: str) -> str:
    """Normalize a company name into a deterministic cache lookup key."""
    return str(company or "").strip().lower()


def _read_from_session(session: Session, company_key: str) -> CompanyResearch | None:
    record = session.get(CompanyResearchCache, company_key)
    if record is None:
        return None
    if record.expires_at <= utcnow():
        return None

    try:
        research = CompanyResearch.model_validate_json(record.payload_json)
    except (ValidationError, ValueError) as exc:
        log_warning("Corrupted research cache entry for '%s': %s", company_key, exc)
        return None

    return research.model_copy(update={"search_mode": "cache"})


def get_cached_research(company: str, *, session: Session | None = None) -> CompanyResearch | None:
    """
    Fetch a non-expired `CompanyResearch` record from the DB cache.
    Returns `None` on cache miss or expiration; sets `search_mode='cache'` on hit.
    """
    company_key = normalize_company_key(company)
    if not company_key:
        return None

    if session is not None:
        return _read_from_session(session, company_key)

    with session_scope() as scoped:
        return _read_from_session(scoped, company_key)


def _write_to_session(
    session: Session,
    company_key: str,
    research: CompanyResearch,
    ttl_seconds: int,
) -> None:
    now = utcnow()
    expires_at = now + timedelta(seconds=ttl_seconds)
    payload_json = research.model_dump_json()

    existing = session.get(CompanyResearchCache, company_key)
    if existing is not None:
        existing.payload_json = payload_json
        existing.search_mode = research.search_mode
        existing.fetched_at = now
        existing.expires_at = expires_at
    else:
        session.add(
            CompanyResearchCache(
                company_key=company_key,
                payload_json=payload_json,
                search_mode=research.search_mode,
                fetched_at=now,
                expires_at=expires_at,
            )
        )
    session.flush()


def set_cached_research(
    research: CompanyResearch,
    *,
    ttl_seconds: int | None = None,
    session: Session | None = None,
) -> None:
    """
    Store or update a `CompanyResearch` entry in the DB cache with the configured TTL.
    No-ops when `ttl_seconds <= 0` or company key is blank.
    """
    company_key = normalize_company_key(research.company)
    if not company_key:
        return

    resolved_ttl = (
        int(ttl_seconds)
        if ttl_seconds is not None
        else int(get_settings().research_cache_ttl_seconds)
    )
    if resolved_ttl <= 0:
        return

    if session is not None:
        _write_to_session(session, company_key, research, resolved_ttl)
        return

    with session_scope() as scoped:
        _write_to_session(scoped, company_key, research, resolved_ttl)


__all__ = [
    "get_cached_research",
    "normalize_company_key",
    "set_cached_research",
]
