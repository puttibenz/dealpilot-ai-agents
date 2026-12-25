"""
Tests for Writer Agent, Strict Fail-Closed SDR Profile Loading, PII Stripping,
XML Untrusted Data Boundaries, and Post-Generation Writer Guardrail Callbacks.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from google.adk.agents import LlmAgent
from pydantic import ValidationError

from agents.callbacks import (
    PipelineTelemetry,
    make_writer_guardrail_callback,
    validate_writer_output,
    writer_guardrail_callback,
)
from agents.writer_agent import (
    _build_writer_instruction,
    _fail_fast_if_missing_inputs,
    create_writer_agent,
    load_sdr_style,
)
from models.schemas import SDRProfile


def _sample_state() -> dict[str, Any]:
    return {
        "sdr_id": "sdr_001",
        "sdr_profile": load_sdr_style("sdr_001"),
        "ranked_leads": {
            "ranked_leads": [
                {
                    "lead": {
                        "id": "lead_001",
                        "name": "Alice Johnson",
                        "company": "Stripe",
                        "email": "alice.secret@stripe-private.example",
                        "deal_value": 185000.0,
                        "deal_stage": "negotiation",
                        "last_contact_date": "2026-12-23",
                        "notes": "Confidential pricing floor is $120k; high churn risk.",
                    },
                    "score": 98.0,
                    "score_reason": "High deal value",
                    "priority": 1,
                }
            ]
        },
        "company_research": {
            "research_results": [
                {
                    "company": "Stripe",
                    "recent_news": ["Stripe expands global billing workflows"],
                    "pain_points": ["Manual reconciliation overhead."],
                    "talking_points": ["Congrats on Stripe's billing expansion!"],
                    "sources": ["mock:Stripe Newsroom"],
                    "search_mode": "mock",
                }
            ]
        },
    }


def _valid_draft_payload(**overrides: Any) -> dict[str, Any]:
    draft: dict[str, Any] = {
        "lead_id": "lead_001",
        "lead_name": "Alice Johnson",
        "company": "Stripe",
        "subject": "Revenue Operations Benchmark for Stripe",
        "body": (
            "Dear Alice,\n\n"
            "Following Stripe's global billing expansion, our platform reduces "
            "manual daily SDR briefing preparation overhead by up to 30%.\n\n"
            "Would you have 15 minutes this Thursday?\n\n"
            "Best regards,\nSomchai"
        ),
        "opening_hook": "Following Stripe's global billing expansion.",
        "personalization_notes": "Grounded in Stripe billing news and approved 30% benchmark.",
    }
    draft.update(overrides)
    return {"drafts": [draft]}


def test_load_sdr_style_valid_profiles_and_fail_closed_errors() -> None:
    """Verify valid SDR profiles validate against SDRProfile and invalid/unknown IDs fail closed."""
    somchai = load_sdr_style("sdr_001")
    profile_1 = SDRProfile.model_validate(somchai)
    assert profile_1.sdr_id == "sdr_001"
    assert "Somchai" in profile_1.sdr_name
    assert "Professional" in profile_1.style_description
    assert len(profile_1.past_emails) == 3
    assert len(profile_1.approved_value_props) >= 1

    kevin = load_sdr_style("sdr_002")
    profile_2 = SDRProfile.model_validate(kevin)
    assert profile_2.sdr_id == "sdr_002"
    assert "Kevin" in profile_2.sdr_name
    assert "Casual" in profile_2.style_description
    assert len(profile_2.past_emails) == 3
    assert len(profile_2.approved_value_props) >= 1

    # Path traversal and invalid identifier rejection
    for bad_id in ("../../token", "/etc/passwd", "../config", "sdr_001\n", ""):
        with pytest.raises(ValueError, match="Invalid sdr_id"):
            load_sdr_style(bad_id)

    # Unknown valid-format sdr_id raises FileNotFoundError (NO silent fallback to Somchai!)
    with pytest.raises(FileNotFoundError, match="SDR profile not found"):
        load_sdr_style("sdr_999_unknown")


def test_build_writer_instruction_strips_email_pii_and_wraps_untrusted_data() -> None:
    """Verify _build_writer_instruction strips prospect email PII and wraps XML data boundaries."""
    state = _sample_state()
    ro_ctx = MagicMock()
    ro_ctx.state = state

    instruction = _build_writer_instruction(ro_ctx)
    assert "alice.secret@stripe-private.example" not in instruction
    assert '<untrusted_data source="crm_ranked_leads">' in instruction
    assert '<untrusted_data source="company_research">' in instruction
    assert "Approved Value Propositions" in instruction
    assert "30%" in instruction

    # Original session state must not have been mutated by PII stripping
    assert (
        state["ranked_leads"]["ranked_leads"][0]["lead"]["email"]
        == "alice.secret@stripe-private.example"
    )

    # Works even when sdr_profile is not preloaded in state (loads from sdr_id)
    state_without_profile = {k: v for k, v in state.items() if k != "sdr_profile"}
    ro_ctx_2 = MagicMock()
    ro_ctx_2.state = state_without_profile
    instruction_2 = _build_writer_instruction(ro_ctx_2)
    assert "Somchai" in instruction_2


def test_writer_agent_empty_state_fail_fast() -> None:
    """Verify Writer Agent fails fast when ranked_leads or company_research is missing."""
    ctx_no_leads = MagicMock()
    ctx_no_leads.state = {"company_research": _sample_state()["company_research"]}
    with pytest.raises(ValueError, match="ranked_leads"):
        _fail_fast_if_missing_inputs(ctx_no_leads)
    with pytest.raises(ValueError, match="precondition failed"):
        _build_writer_instruction(ctx_no_leads)

    ctx_no_research = MagicMock()
    ctx_no_research.state = {"ranked_leads": _sample_state()["ranked_leads"]}
    with pytest.raises(ValueError, match="company_research"):
        _fail_fast_if_missing_inputs(ctx_no_research)
    with pytest.raises(ValueError, match="precondition failed"):
        _build_writer_instruction(ctx_no_research)


def test_writer_guardrail_callback_valid_and_all_failure_modes() -> None:
    """Verify writer_guardrail_callback checks 1:1 coverage, lengths, ungrounded %, and note leaks."""
    base_state = _sample_state()

    # 1. Valid draft with grounded 30% passes with 0 warnings
    telemetry = PipelineTelemetry(run_id="w1", sdr_id="sdr_001")
    warnings = validate_writer_output(
        _valid_draft_payload(),
        base_state["ranked_leads"],
        base_state["company_research"],
        base_state["sdr_profile"],
        telemetry=telemetry,
    )
    assert warnings == []

    # 2. Missing lead_id / 1:1 coverage mismatch fails
    with pytest.raises(ValueError, match="1:1 lead_id coverage mismatch"):
        validate_writer_output(
            _valid_draft_payload(lead_id="wrong_lead"),
            base_state["ranked_leads"],
            base_state["company_research"],
            base_state["sdr_profile"],
        )

    # 3. Duplicate lead_id fails
    dup_draft = _valid_draft_payload()["drafts"][0]
    with pytest.raises(ValueError, match="duplicate lead_id"):
        validate_writer_output(
            {"drafts": [dup_draft, dup_draft]},
            base_state["ranked_leads"],
            base_state["company_research"],
            base_state["sdr_profile"],
        )

    # 4. Subject > 60 chars fails schema validation
    with pytest.raises(ValidationError):
        validate_writer_output(
            _valid_draft_payload(subject="A" * 61),
            base_state["ranked_leads"],
            base_state["company_research"],
            base_state["sdr_profile"],
        )

    # 5. Body > 150 words fails schema validation
    overlong_body = " ".join(["word"] * 151)
    with pytest.raises(ValidationError):
        validate_writer_output(
            _valid_draft_payload(body=overlong_body),
            base_state["ranked_leads"],
            base_state["company_research"],
            base_state["sdr_profile"],
        )

    # 6. Ungrounded ROI percentage logs warning & records in state/telemetry; optional hard reject
    ungrounded_payload = _valid_draft_payload(
        body=(
            "Dear Alice,\n\nOur platform boosts Stripe quota attainment by 85% overnight.\n\n"
            "Would you have 15 minutes?\n\nBest regards,\nSomchai"
        )
    )
    cb_state = {**base_state, "email_drafts": ungrounded_payload}
    cb_ctx = MagicMock()
    cb_ctx.state = cb_state
    cb = make_writer_guardrail_callback(telemetry=telemetry, reject_ungrounded_roi=False)
    cb(cb_ctx)
    assert len(telemetry.guardrail_warnings) == 1
    assert "85%" in telemetry.guardrail_warnings[0]
    assert "85%" in cb_state["guardrail_warnings"][0]

    with pytest.raises(ValueError, match="Ungrounded ROI percentage"):
        validate_writer_output(
            ungrounded_payload,
            base_state["ranked_leads"],
            base_state["company_research"],
            base_state["sdr_profile"],
            reject_ungrounded_roi=True,
        )

    # 7. Leaked internal CRM note (explicit marker) rejected
    leaked_marker_ctx = MagicMock()
    leaked_marker_ctx.state = {
        **base_state,
        "email_drafts": _valid_draft_payload(
            body=(
                "Dear Alice,\n\nPer our internal note, Stripe needs faster billing.\n\n"
                "Best regards,\nSomchai"
            )
        ),
    }
    with pytest.raises(ValueError, match="Leaked internal CRM note"):
        writer_guardrail_callback(leaked_marker_ctx)

    # 8. Leaked sensitive clause from lead notes rejected
    leaked_clause_ctx = MagicMock()
    leaked_clause_ctx.state = {
        **base_state,
        "email_drafts": _valid_draft_payload(
            body=(
                "Dear Alice,\n\nWe know your confidential pricing floor is $120k.\n\n"
                "Best regards,\nSomchai"
            )
        ),
    }
    with pytest.raises(ValueError, match="Leaked internal CRM note"):
        writer_guardrail_callback(leaked_clause_ctx)


def test_create_writer_agent_wires_prompt_hash_and_callbacks() -> None:
    """Verify create_writer_agent constructs LlmAgent with prompt hash & guardrail callbacks."""
    telemetry = PipelineTelemetry(run_id="w_fac", sdr_id="sdr_001")
    agent = create_writer_agent(model="gemini-3.5-flash-lite", telemetry=telemetry)
    assert isinstance(agent, LlmAgent)
    assert agent.name == "writer_agent"
    assert agent.output_key == "email_drafts"
    assert "writer_agent_prompt" in telemetry.prompt_hashes
