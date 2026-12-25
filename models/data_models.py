"""
Backward-compatible re-exports of canonical DealPilot domain models.
All domain models are defined as Pydantic v2 schemas in `models.schemas`.
"""

from models.schemas import CompanyResearch, Lead, RankedLead

__all__ = ["Lead", "RankedLead", "CompanyResearch"]
