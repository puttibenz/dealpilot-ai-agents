"""
CRM Tools — Lead scoring, input sanitization, and CRM data fetching.
"""

from __future__ import annotations

import csv
import os
import re
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from models.data_models import Lead, RankedLead


def sanitize_lead_input(text: str) -> str:
    """
    Prevent prompt injection from CRM data.
    Remove patterns that might be instruction injections.
    """
    if not text:
        return ""

    if os.getenv("ENABLE_INPUT_SANITIZATION", "true").lower() == "false":
        return text.strip()

    patterns = [
        r"ignore previous instructions",
        r"system prompt",
        r"<\|.*?\|>",
        r"\[INST\].*?\[/INST\]",
    ]
    for pattern in patterns:
        text = re.sub(pattern, "", text, flags=re.IGNORECASE)
    return text.strip()


def lead_to_dict(lead: Lead) -> dict:
    """Serialize a Lead dataclass into a JSON-safe dictionary."""
    return {
        "id": lead.id,
        "name": lead.name,
        "company": lead.company,
        "email": lead.email,
        "deal_value": lead.deal_value,
        "deal_stage": lead.deal_stage,
        "last_contact_date": lead.last_contact_date.strftime("%Y-%m-%d"),
        "notes": lead.notes,
    }


def dict_to_lead(data: dict) -> Lead:
    """Deserialize a dictionary into a Lead dataclass."""
    raw_date = str(data.get("last_contact_date", "")).strip()
    try:
        last_contact_date = datetime.strptime(raw_date, "%Y-%m-%d")
    except ValueError:
        last_contact_date = datetime.now()

    return Lead(
        id=str(data["id"]),
        name=sanitize_lead_input(str(data["name"])),
        company=sanitize_lead_input(str(data["company"])),
        email=sanitize_lead_input(str(data["email"])),
        deal_value=float(data["deal_value"]),
        deal_stage=str(data["deal_stage"]).strip().lower(),
        last_contact_date=last_contact_date,
        notes=sanitize_lead_input(str(data.get("notes") or "")) or None,
    )


def ranked_lead_to_dict(rl: RankedLead) -> dict:
    """Serialize a RankedLead dataclass into a JSON-safe dictionary."""
    return {
        "lead": lead_to_dict(rl.lead),
        "score": rl.score,
        "score_reason": rl.score_reason,
        "priority": rl.priority,
    }


def fetch_leads_from_csv(filepath: str) -> List[Lead]:
    """
    Fetch leads from a CSV file, applying prompt-injection sanitization.
    """
    resolved = Path(filepath)
    if not resolved.is_absolute() and not resolved.exists():
        resolved = Path(__file__).resolve().parent.parent / filepath

    leads: List[Lead] = []
    with open(resolved, mode="r", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        for row in reader:
            try:
                last_contact_date = datetime.strptime(
                    row["last_contact_date"].strip(), "%Y-%m-%d"
                )
            except ValueError:
                last_contact_date = datetime.now()

            name = sanitize_lead_input(row["name"])
            company = sanitize_lead_input(row["company"])
            email = sanitize_lead_input(row["email"])
            notes = sanitize_lead_input(row.get("notes", ""))

            lead = Lead(
                id=row["id"].strip(),
                name=name,
                company=company,
                email=email,
                deal_value=float(row["deal_value"]),
                deal_stage=row["deal_stage"].strip().lower(),
                last_contact_date=last_contact_date,
                notes=notes if notes else None,
            )
            leads.append(lead)
    return leads


def score_lead(lead: Lead, ref_date: Optional[datetime] = None) -> float:
    """
    Calculate Lead score according to:
    score = (deal_value_normalized * 0.4) + (days_since_last_contact_inverse * 0.3) + (deal_stage_weight * 0.3)
    """
    if ref_date is None:
        ref_date = datetime.now()

    # 1. Normalization of deal_value (max $150,000 counts as 100 points)
    deal_value_normalized = min(lead.deal_value / 150000.0, 1.0) * 100.0

    # 2. Normalization of days_since_last_contact (deduct 3 points per day)
    lead_date = lead.last_contact_date.replace(tzinfo=None)
    reference = ref_date.replace(tzinfo=None)

    days_since_contact = max(0, (reference - lead_date).days)
    days_inverse_normalized = max(0.0, 100.0 - (days_since_contact * 3.0))

    # 3. Weight of deal_stage
    stage_weights = {
        "negotiation": 100.0,
        "proposal": 75.0,
        "qualified": 50.0,
        "prospecting": 25.0,
    }
    stage_weight = stage_weights.get(lead.deal_stage.lower(), 0.0)

    score = (
        (deal_value_normalized * 0.4)
        + (days_inverse_normalized * 0.3)
        + (stage_weight * 0.3)
    )
    return round(score, 2)


def rank_leads(
    leads: List[Lead], top_n: int = 5, ref_date: Optional[datetime] = None
) -> List[RankedLead]:
    """
    Rank Leads by score descending and return the top_n leads.
    """
    if ref_date is None:
        ref_date = datetime.now()

    scored_leads = []
    for lead in leads:
        score = score_lead(lead, ref_date)

        lead_date = lead.last_contact_date.replace(tzinfo=None)
        reference = ref_date.replace(tzinfo=None)
        days = max(0, (reference - lead_date).days)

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
            reason_parts.append(
                f"No contact for {days} days, needs immediate follow-up"
            )

        scored_leads.append((lead, score, " | ".join(reason_parts)))

    scored_leads.sort(key=lambda x: x[1], reverse=True)

    ranked_leads: List[RankedLead] = []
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
