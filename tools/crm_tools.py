"""
CRM Tools — Strict Lead CSV ingestion, prompt-injection & CSV formula sanitization,
suppression filtering, UTC-safe deterministic scoring, and lead ranking.
"""

from __future__ import annotations

import csv
import math
import os
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from config import PROJECT_ROOT
from models.schemas import Lead, RankedLead
from security.paths import safe_resolve_path
from security.policies import sanitize_csv_cell, sanitize_untrusted_text
from utils.logging import log_warning

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VALID_DEAL_STAGES = frozenset({"prospecting", "qualified", "proposal", "negotiation"})
_TRUTHY_STRINGS = frozenset({"1", "true", "yes", "y", "on"})


def _is_input_sanitization_enabled() -> bool:
    return os.getenv("ENABLE_INPUT_SANITIZATION", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def sanitize_lead_input(text: str) -> str:
    """
    Prevent prompt injection and spreadsheet formula injection in CRM fields.
    """
    if not text:
        return ""
    enabled = _is_input_sanitization_enabled()
    cleaned = sanitize_untrusted_text(str(text), enabled=enabled)
    if enabled:
        cleaned = sanitize_csv_cell(cleaned)
    return cleaned


def _sanitize_crm_field(value: Any, *, apply_csv_guard: bool = True) -> str:
    raw = "" if value is None else str(value)
    enabled = _is_input_sanitization_enabled()
    cleaned = sanitize_untrusted_text(raw, enabled=enabled)
    if apply_csv_guard:
        cleaned = sanitize_csv_cell(cleaned)
    return cleaned


def _parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in _TRUTHY_STRINGS


def _parse_deal_value(raw_value: Any) -> float:
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError("deal_value is missing or invalid.")
    if isinstance(raw_value, (int, float)):
        val = float(raw_value)
    else:
        cleaned = str(raw_value).strip()
        if not cleaned:
            raise ValueError("deal_value is empty.")
        val = float(cleaned)
    if math.isnan(val) or math.isinf(val) or val < 0.0:
        raise ValueError(f"deal_value must be a finite non-negative number (got {raw_value!r}).")
    return val


def _parse_contact_date(raw_value: Any) -> date:
    """Strictly parse a YYYY-MM-DD or ISO-8601 date/datetime into a UTC date."""
    if isinstance(raw_value, datetime):
        if raw_value.tzinfo is not None:
            return raw_value.astimezone(UTC).date()
        return raw_value.date()
    if isinstance(raw_value, date) and not isinstance(raw_value, bool):
        return raw_value
    if not isinstance(raw_value, str):
        raise ValueError(f"Unsupported last_contact_date type: {type(raw_value).__name__}")

    raw = raw_value.strip()
    if not raw:
        raise ValueError("last_contact_date is empty.")
    if _DATE_ONLY_RE.fullmatch(raw):
        return datetime.strptime(raw, "%Y-%m-%d").date()

    # Accept ISO-8601 datetimes and normalize tz-aware timestamps to UTC
    parsed_dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed_dt.tzinfo is not None:
        return parsed_dt.astimezone(UTC).date()
    return parsed_dt.date()


def _to_utc_date(value: date | datetime) -> date:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(UTC).date()
        return value.date()
    if isinstance(value, date) and not isinstance(value, bool):
        return value
    raise TypeError(f"Expected date or datetime, got {type(value).__name__}")


def lead_to_dict(lead: Lead) -> dict:
    """Serialize a Lead model into a JSON-safe dictionary."""
    return {
        "id": lead.id,
        "name": lead.name,
        "company": lead.company,
        "email": str(lead.email),
        "deal_value": lead.deal_value,
        "deal_stage": lead.deal_stage,
        "last_contact_date": lead.last_contact_date.strftime("%Y-%m-%d"),
        "do_not_contact": bool(getattr(lead, "do_not_contact", False)),
        "notes": lead.notes,
    }


def dict_to_lead(data: dict) -> Lead:
    """Deserialize and validate a dictionary into a canonical Lead model."""
    last_contact_date = _parse_contact_date(data.get("last_contact_date"))
    deal_value = _parse_deal_value(data.get("deal_value"))

    lead_id = _sanitize_crm_field(data.get("id", "")).strip()
    name = _sanitize_crm_field(data.get("name", ""))
    company = _sanitize_crm_field(data.get("company", ""))
    email = _sanitize_crm_field(data.get("email", "")).strip()
    deal_stage = _sanitize_crm_field(data.get("deal_stage", "")).strip().lower()
    if deal_stage not in _VALID_DEAL_STAGES:
        raise ValueError(f"Invalid deal_stage: {deal_stage!r}")

    notes_clean = _sanitize_crm_field(data.get("notes") or "")
    kwargs: dict[str, Any] = {
        "id": lead_id,
        "name": name,
        "company": company,
        "email": email,
        "deal_value": deal_value,
        "deal_stage": deal_stage,
        "last_contact_date": last_contact_date,
        "do_not_contact": _parse_bool_flag(data.get("do_not_contact", False)),
        "notes": notes_clean or None,
    }
    for optional_key in ("timezone", "locale", "crm_source", "external_id"):
        if optional_key in data and data[optional_key] is not None:
            kwargs[optional_key] = _sanitize_crm_field(data[optional_key])

    return Lead(**kwargs)


def ranked_lead_to_dict(rl: RankedLead) -> dict:
    """Serialize a RankedLead model into a JSON-safe dictionary."""
    return {
        "lead": lead_to_dict(rl.lead),
        "score": rl.score,
        "score_reason": rl.score_reason,
        "priority": rl.priority,
    }


def _resolve_csv_path(filepath: str | Path, *, allowed_dir: Path | None = None) -> Path:
    raw = Path(filepath)
    if allowed_dir is not None:
        base = Path(allowed_dir).resolve(strict=False)
        if not raw.is_absolute():
            # Allow project-relative paths like "data/mock_crm.csv" when they resolve inside allowed_dir
            project_candidate = (PROJECT_ROOT / raw).resolve(strict=False)
            if project_candidate.is_relative_to(base):
                return safe_resolve_path(project_candidate, base, allowed_suffixes=(".csv",))
        return safe_resolve_path(raw, base, allowed_suffixes=(".csv",))

    if not raw.is_absolute() and not raw.exists():
        return PROJECT_ROOT / raw
    return raw


def fetch_leads_from_csv(
    filepath: str | Path,
    *,
    allowed_dir: Path | None = None,
    strict: bool = False,
    suppressed_emails: set[str] | None = None,
) -> list[Lead]:
    """
    Fetch leads from a CSV file with strict row validation, prompt-injection & CSV formula
    sanitization, optional path containment, and opt-out / suppression filtering.
    """
    resolved = _resolve_csv_path(filepath, allowed_dir=allowed_dir)
    normalized_suppressed = {
        e.strip().lower() for e in (suppressed_emails or set()) if isinstance(e, str) and e.strip()
    }

    leads: list[Lead] = []
    with open(resolved, encoding="utf-8", newline="") as file:
        reader = csv.DictReader(file)
        for row_num, row in enumerate(reader, start=2):
            try:
                if row is None:
                    raise ValueError("Empty CSV row.")

                last_contact_date = _parse_contact_date(row.get("last_contact_date"))
                deal_value = _parse_deal_value(row.get("deal_value"))

                lead_id = _sanitize_crm_field(row.get("id", "")).strip()
                name = _sanitize_crm_field(row.get("name", ""))
                company = _sanitize_crm_field(row.get("company", ""))
                email = _sanitize_crm_field(row.get("email", "")).strip()
                deal_stage = _sanitize_crm_field(row.get("deal_stage", "")).strip().lower()
                notes = _sanitize_crm_field(row.get("notes", ""))
                do_not_contact = _parse_bool_flag(row.get("do_not_contact", False))

                if deal_stage not in _VALID_DEAL_STAGES:
                    raise ValueError(f"Unsupported deal_stage '{deal_stage}'.")

                lead = Lead(
                    id=lead_id,
                    name=name,
                    company=company,
                    email=email,
                    deal_value=deal_value,
                    deal_stage=deal_stage,  # type: ignore[arg-type]
                    last_contact_date=last_contact_date,
                    do_not_contact=do_not_contact,
                    crm_source="csv",
                    notes=notes or None,
                )
            except (ValueError, KeyError, TypeError, ValidationError) as exc:
                if strict:
                    raise ValueError(f"Invalid CRM CSV row {row_num}: {exc}") from exc
                log_warning("Skipping invalid CRM CSV row %d: %s", row_num, exc)
                continue

            if lead.do_not_contact:
                continue
            if str(lead.email).strip().lower() in normalized_suppressed:
                continue

            leads.append(lead)

    return leads


def score_lead(lead: Lead, ref_date: date | datetime | None = None) -> float:
    """
    Calculate deterministic Lead priority score (0-100):
    score = (deal_value_normalized * 0.4) + (days_since_last_contact_inverse * 0.3) + (deal_stage_weight * 0.3)
    """
    reference_date = datetime.now(UTC).date() if ref_date is None else _to_utc_date(ref_date)
    lead_date = _to_utc_date(lead.last_contact_date)

    # 1. Normalization of deal_value (max $150,000 counts as 100 points)
    deal_value_normalized = min(max(lead.deal_value, 0.0) / 150000.0, 1.0) * 100.0

    # 2. Normalization of days_since_last_contact (deduct 3 points per day)
    days_since_contact = max(0, (reference_date - lead_date).days)
    days_inverse_normalized = max(0.0, 100.0 - (days_since_contact * 3.0))

    # 3. Weight of deal_stage
    stage_weights = {
        "negotiation": 100.0,
        "proposal": 75.0,
        "qualified": 50.0,
        "prospecting": 25.0,
    }
    stage_weight = stage_weights.get(lead.deal_stage.lower(), 0.0)

    score = (deal_value_normalized * 0.4) + (days_inverse_normalized * 0.3) + (stage_weight * 0.3)
    return round(score, 2)


def rank_leads(
    leads: list[Lead],
    top_n: int = 5,
    ref_date: date | datetime | None = None,
    *,
    suppressed_emails: set[str] | None = None,
) -> list[RankedLead]:
    """
    Rank eligible leads by priority score descending and return the top_n leads.
    Filters out do_not_contact leads and suppressed email addresses.
    """
    if isinstance(top_n, bool) or top_n < 1:
        raise ValueError(f"top_n must be >= 1 (got {top_n!r}).")

    reference_date = datetime.now(UTC).date() if ref_date is None else _to_utc_date(ref_date)
    normalized_suppressed = {
        e.strip().lower() for e in (suppressed_emails or set()) if isinstance(e, str) and e.strip()
    }

    scored_leads: list[tuple[Lead, float, str]] = []
    for lead in leads:
        if getattr(lead, "do_not_contact", False):
            continue
        if str(lead.email).strip().lower() in normalized_suppressed:
            continue

        score = score_lead(lead, reference_date)
        lead_date = _to_utc_date(lead.last_contact_date)
        days = max(0, (reference_date - lead_date).days)

        reason_parts = []
        if lead.deal_value >= 100000:
            reason_parts.append(f"High deal value (${lead.deal_value:,.2f})")
        elif lead.deal_value >= 50000:
            reason_parts.append(f"Good deal value (${lead.deal_value:,.2f})")
        else:
            reason_parts.append(f"Entry-level deal value (${lead.deal_value:,.2f})")

        if lead.deal_stage == "negotiation":
            reason_parts.append("In final negotiation stage")
        elif lead.deal_stage == "proposal":
            reason_parts.append("In proposal stage")
        elif lead.deal_stage == "qualified":
            reason_parts.append("Qualified lead stage")
        else:
            reason_parts.append("In prospecting stage")

        if days <= 2:
            reason_parts.append("Contacted recently, high engagement momentum")
        elif days <= 7:
            reason_parts.append(f"Last contacted {days} days ago, active")
        else:
            reason_parts.append(f"No contact for {days} days, needs immediate follow-up")

        scored_leads.append((lead, score, " | ".join(reason_parts)))

    scored_leads.sort(key=lambda x: x[1], reverse=True)

    ranked_leads: list[RankedLead] = []
    for i, (lead, score, score_reason) in enumerate(scored_leads[:top_n]):
        ranked_leads.append(
            RankedLead(
                lead=lead,
                score=score,
                score_reason=score_reason,
                priority=i + 1,
            )
        )
    return ranked_leads


__all__ = [
    "dict_to_lead",
    "fetch_leads_from_csv",
    "lead_to_dict",
    "rank_leads",
    "ranked_lead_to_dict",
    "sanitize_lead_input",
    "score_lead",
]
