"""
Writer Agent — Agent 3
Drafts personalized outreach emails for all ranked leads matching SDR style via few-shot learning.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List, Optional

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from pydantic import BaseModel, Field

from config import build_adk_gemini_model, get_settings


class DraftEmailSchema(BaseModel):
    subject: str = Field(
        description="Catchy and brief email subject line, max 60 characters"
    )
    body: str = Field(
        description="Email body text, under 150 words, matching the style and persona of the SDR"
    )
    opening_hook: str = Field(
        description="The opening hook sentence connecting to company news or pain points"
    )
    personalization_notes: str = Field(
        description="Explanatory notes on how the email was personalized for the prospect"
    )


class LeadEmailDraftSchema(DraftEmailSchema):
    lead_id: str = Field(description="Lead ID from ranked_leads")
    lead_name: str = Field(description="Prospect contact name")
    company: str = Field(description="Prospect company name")


class WriterAgentOutputSchema(BaseModel):
    drafts: List[LeadEmailDraftSchema] = Field(
        description="Personalized email drafts for every prioritized lead"
    )


PROMPT_PATH = (
    Path(__file__).resolve().parent.parent / "prompts" / "writer_agent_prompt.txt"
)
WRITER_AGENT_INSTRUCTION = PROMPT_PATH.read_text(encoding="utf-8")


def load_sdr_style(sdr_id: str) -> dict:
    """
    Load SDR writing style profile and sample emails from JSON file.

    Args:
        sdr_id: The ID of the SDR (e.g., sdr_001, sdr_002).

    Returns:
        Dictionary containing writing style profile and few-shot email templates.
    """
    sdr_dir = Path(__file__).resolve().parent.parent / "data" / "sdr_styles"
    file_path = sdr_dir / f"{sdr_id}.json"

    if not file_path.exists():
        file_path = sdr_dir / "sdr_001.json"
        if not file_path.exists():
            return {
                "sdr_id": "default",
                "sdr_name": "General Sales Assistant",
                "style_description": "Standard, polite, and concise style",
                "past_emails": [],
            }

    with open(file_path, "r", encoding="utf-8") as f:
        return json.load(f)


def _safe_state_dict(state: Any, key: str) -> Any:
    val = state.get(key) if hasattr(state, "get") else None
    if isinstance(val, str):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val
    return val


def _build_writer_instruction(readonly_context: ReadonlyContext) -> str:
    settings = get_settings()
    state = readonly_context.state

    ranked_leads = _safe_state_dict(state, "ranked_leads")
    company_research = _safe_state_dict(state, "company_research")
    sdr_profile = _safe_state_dict(state, "sdr_profile")

    if not isinstance(sdr_profile, dict):
        sdr_id = (
            state.get("sdr_id") if hasattr(state, "get") else None
        ) or settings.default_sdr_id
        sdr_profile = load_sdr_style(str(sdr_id))

    if not ranked_leads and not company_research:
        return WRITER_AGENT_INSTRUCTION

    past_examples = []
    for idx, sample in enumerate(sdr_profile.get("past_emails", []), 1):
        past_examples.append(
            f"Example #{idx}:\nSubject: {sample.get('subject')}\nBody:\n{sample.get('body')}"
        )

    return (
        f"{WRITER_AGENT_INSTRUCTION}\n\n"
        f"--- SDR Profile & Few-Shot Examples ---\n"
        f"SDR ID: {sdr_profile.get('sdr_id')}\n"
        f"SDR Name: {sdr_profile.get('sdr_name')}\n"
        f"Style Description: {sdr_profile.get('style_description')}\n"
        + "\n\n".join(past_examples)
        + "\n\n--- Ranked Leads (from CRM Agent) ---\n"
        + json.dumps(ranked_leads or {}, ensure_ascii=False, indent=2)
        + "\n\n--- Company Research (from Research Agent) ---\n"
        + json.dumps(company_research or {}, ensure_ascii=False, indent=2)
        + "\n\nDraft one personalized email for EVERY lead in ranked_leads and return WriterAgentOutputSchema."
    )


def create_writer_agent(model: Optional[str] = None) -> LlmAgent:
    """Create a Writer Agent using the centralized model configuration."""
    resolved_model = build_adk_gemini_model(model)
    return LlmAgent(
        name="writer_agent",
        description="Agent for drafting personalized sales outreach emails matching SDR personas.",
        model=resolved_model,
        instruction=_build_writer_instruction,
        output_schema=WriterAgentOutputSchema,
        output_key="email_drafts",
    )


writer_agent = create_writer_agent()
