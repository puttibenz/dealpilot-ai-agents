"""
Writer Agent — Stage 3
Drafts persona-matched B2B outreach emails grounded in verified company research
and approved SDR value propositions. Strips prospect email PII from LLM context,
wraps untrusted external inputs in XML data boundaries, enforces strict SDR profile
loading (fail-closed, zero fallback), and validates outputs via writer_guardrail_callback.
Zero import-time instantiation side effects.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext

from agents.callbacks import (
    PipelineTelemetry,
    make_writer_guardrail_callback,
    safe_state_dict,
)
from config import PROJECT_ROOT, build_adk_gemini_model, get_settings
from models.schemas import (
    DraftEmailSchema,
    LeadEmailDraft,
    LeadEmailDraftSchema,
    SDRProfile,
    WriterAgentOutput,
    WriterAgentOutputSchema,
)
from prompts.loader import load_prompt
from security.paths import safe_resolve_path, validate_identifier
from security.policies import wrap_untrusted_data


def load_sdr_style(sdr_id: str) -> dict[str, Any]:
    """
    Load and validate an SDR writing persona JSON profile from `data/sdr_styles/`.

    Enforces strict identifier validation and path containment, validates the loaded JSON
    against `SDRProfile`, and raises `FileNotFoundError` for unknown SDR IDs (never falls
    back silently to another SDR persona).
    """
    validated_id = validate_identifier(sdr_id, field_name="sdr_id")
    sdr_dir = PROJECT_ROOT / "data" / "sdr_styles"
    file_path = safe_resolve_path(
        f"{validated_id}.json",
        sdr_dir,
        allowed_suffixes=(".json",),
    )
    if not file_path.is_file():
        raise FileNotFoundError(
            f"SDR profile not found for sdr_id={validated_id!r} at '{file_path}'."
        )

    raw_data = json.loads(file_path.read_text(encoding="utf-8"))
    profile = SDRProfile.model_validate(raw_data)
    return profile.model_dump(mode="json")


def _strip_prospect_pii(ranked_leads: Any) -> Any:
    """Remove prospect email PII from ranked_leads before injecting into LLM prompts."""
    if not isinstance(ranked_leads, dict):
        return ranked_leads

    cleaned = copy.deepcopy(ranked_leads)
    items = cleaned.get("ranked_leads")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("lead"), dict):
                item["lead"].pop("email", None)
    return cleaned


def _fail_fast_if_missing_inputs(callback_context: Any) -> None:
    """Fail fast before LLM invocation if ranked_leads or company_research is missing."""
    state = getattr(callback_context, "state", None)
    ranked_leads = safe_state_dict(state, "ranked_leads")
    company_research = safe_state_dict(state, "company_research")

    has_leads = (
        isinstance(ranked_leads, dict)
        and isinstance(ranked_leads.get("ranked_leads"), list)
        and len(ranked_leads["ranked_leads"]) > 0
    )
    has_research = (
        isinstance(company_research, dict)
        and isinstance(company_research.get("research_results"), list)
        and len(company_research["research_results"]) > 0
    )

    if not has_leads:
        raise ValueError(
            "Writer Agent precondition failed: session.state['ranked_leads'] is missing or empty."
        )
    if not has_research:
        raise ValueError(
            "Writer Agent precondition failed: session.state['company_research'] is missing or empty."
        )
    return None


def _build_writer_instruction(readonly_context: ReadonlyContext) -> str:
    settings = get_settings()
    prompt = load_prompt("writer_agent_prompt")
    state = readonly_context.state

    ranked_leads = safe_state_dict(state, "ranked_leads")
    company_research = safe_state_dict(state, "company_research")
    sdr_profile = safe_state_dict(state, "sdr_profile")

    has_leads = (
        isinstance(ranked_leads, dict)
        and isinstance(ranked_leads.get("ranked_leads"), list)
        and len(ranked_leads["ranked_leads"]) > 0
    )
    has_research = (
        isinstance(company_research, dict)
        and isinstance(company_research.get("research_results"), list)
        and len(company_research["research_results"]) > 0
    )
    if not has_leads or not has_research:
        raise ValueError(
            "Writer Agent precondition failed: ranked_leads and company_research are required."
        )

    if not isinstance(sdr_profile, dict):
        sdr_id = (state.get("sdr_id") if hasattr(state, "get") else None) or settings.default_sdr_id
        sdr_profile = load_sdr_style(str(sdr_id))
    else:
        sdr_profile = SDRProfile.model_validate(sdr_profile).model_dump(mode="json")

    past_examples: list[str] = []
    for idx, sample in enumerate(sdr_profile.get("past_emails", []), 1):
        past_examples.append(
            f"Example #{idx}:\nSubject: {sample.get('subject')}\nBody:\n{sample.get('body')}"
        )

    approved_props = sdr_profile.get("approved_value_props", [])
    props_block = (
        "\n".join(f"- {prop}" for prop in approved_props)
        if approved_props
        else "- (No numerical ROI benchmarks approved; avoid citing percentage figures.)"
    )

    pii_stripped_leads = _strip_prospect_pii(ranked_leads)
    wrapped_leads = wrap_untrusted_data(
        "crm_ranked_leads",
        json.dumps(pii_stripped_leads, ensure_ascii=False, indent=2),
    )
    wrapped_research = wrap_untrusted_data(
        "company_research",
        json.dumps(company_research, ensure_ascii=False, indent=2),
    )

    return (
        f"{prompt.content}\n\n"
        f"--- SDR Profile & Approved Value Propositions ---\n"
        f"SDR ID: {sdr_profile.get('sdr_id')}\n"
        f"SDR Name: {sdr_profile.get('sdr_name')}\n"
        f"Style Description: {sdr_profile.get('style_description')}\n\n"
        f"Approved Value Propositions (ONLY approved numerical metrics/claims):\n"
        f"{props_block}\n\n"
        f"--- Few-Shot Persona Examples ---\n"
        + "\n\n".join(past_examples)
        + "\n\n--- Ranked Leads (Prospect PII Stripped) ---\n"
        + wrapped_leads
        + "\n\n--- Company Research Dossiers ---\n"
        + wrapped_research
        + "\n\nDraft exactly one personalized email for EVERY lead_id in ranked_leads "
        + "and return a valid JSON object matching WriterAgentOutput."
    )


def create_writer_agent(
    model: str | None = None,
    *,
    telemetry: PipelineTelemetry | None = None,
    reject_ungrounded_roi: bool = False,
) -> LlmAgent:
    """Create a Writer Agent wired with prompt versioning, PII stripping, and guardrails."""
    settings = get_settings()
    prompt = load_prompt("writer_agent_prompt")
    if telemetry is not None:
        telemetry.record_prompt_hash(prompt.name, prompt.sha256)

    resolved_model_name = model or settings.writer_model or settings.adk_model
    resolved_model = build_adk_gemini_model(resolved_model_name, temperature=0.5)

    guardrail_cb = make_writer_guardrail_callback(
        telemetry=telemetry,
        reject_ungrounded_roi=reject_ungrounded_roi,
    )

    before_callbacks: list[Any] = [_fail_fast_if_missing_inputs]
    if telemetry is not None:
        before_callbacks.append(telemetry.before_agent_callback)

    after_callbacks: list[Any] = [guardrail_cb]
    if telemetry is not None:
        after_callbacks.append(telemetry.after_agent_callback)

    return LlmAgent(
        name="writer_agent",
        description="Agent for drafting personalized sales outreach emails matching SDR personas.",
        model=resolved_model,
        instruction=_build_writer_instruction,
        output_schema=WriterAgentOutput,
        output_key="email_drafts",
        before_agent_callback=before_callbacks,
        after_agent_callback=after_callbacks,
        before_model_callback=(telemetry.before_model_callback if telemetry is not None else None),
        after_model_callback=(telemetry.after_model_callback if telemetry is not None else None),
    )


__all__ = [
    "DraftEmailSchema",
    "LeadEmailDraft",
    "LeadEmailDraftSchema",
    "WriterAgentOutput",
    "WriterAgentOutputSchema",
    "create_writer_agent",
    "load_sdr_style",
]
