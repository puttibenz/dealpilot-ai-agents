"""
Tests for CRM Tools, DeterministicCRMStage (Zero LLM Calls), and CRM Agent Factory.
"""

from __future__ import annotations

import csv
import json
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from google.adk.agents import LlmAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from sqlalchemy.orm import Session

from agents.callbacks import PipelineTelemetry
from agents.crm_agent import _build_legacy_crm_instruction, create_crm_agent
from agents.crm_stage import DeterministicCRMStage, create_crm_stage
from models.data_models import CompanyResearch as LegacyCompanyResearch
from models.data_models import Lead as LegacyLead
from models.data_models import RankedLead as LegacyRankedLead
from models.schemas import CRMAgentOutput, Lead
from services.crm_repository import PostgresCRMRepository
from tools.crm_tools import (
    dict_to_lead,
    fetch_leads_from_csv,
    lead_to_dict,
    rank_leads,
    ranked_lead_to_dict,
    score_lead,
)


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> Path:
    fieldnames = [
        "id",
        "name",
        "company",
        "email",
        "deal_value",
        "deal_stage",
        "last_contact_date",
        "do_not_contact",
        "notes",
    ]
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fieldnames})
    return path


def test_fetch_leads_from_csv_validation_formula_injection_and_suppression(
    tmp_path: Path,
) -> None:
    """Verify tmp_path CSV parsing, malformed row skipping, formula neutralization, and suppression."""
    csv_path = _write_csv(
        tmp_path / "leads.csv",
        [
            {
                "id": "lead_ok_1",
                "name": "Alice Smith",
                "company": "Stripe",
                "email": "alice@stripe.example",
                "deal_value": "150000",
                "deal_stage": "negotiation",
                "last_contact_date": "2026-12-23",
                "do_not_contact": "false",
                "notes": "=CMD|' /C calc'!A0",
            },
            {
                "id": "lead_ok_2",
                "name": "+12345",
                "company": "-Corp",
                "email": "bob@acme.example",
                "deal_value": "80000",
                "deal_stage": "proposal",
                "last_contact_date": "2026-12-22T23:30:00-05:00",
                "do_not_contact": "false",
                "notes": "@SUM(A1:A10)",
            },
            {
                "id": "lead_bad_date",
                "name": "Bad Date",
                "company": "FailCo",
                "email": "bad@fail.example",
                "deal_value": "50000",
                "deal_stage": "qualified",
                "last_contact_date": "not-a-date",
                "do_not_contact": "false",
                "notes": "",
            },
            {
                "id": "lead_neg_val",
                "name": "Neg Value",
                "company": "FailCo",
                "email": "neg@fail.example",
                "deal_value": "-1000",
                "deal_stage": "qualified",
                "last_contact_date": "2026-12-20",
                "do_not_contact": "false",
                "notes": "",
            },
            {
                "id": "lead_nan_val",
                "name": "NaN Value",
                "company": "FailCo",
                "email": "nan@fail.example",
                "deal_value": "NaN",
                "deal_stage": "qualified",
                "last_contact_date": "2026-12-20",
                "do_not_contact": "false",
                "notes": "",
            },
            {
                "id": "lead_bad_stage",
                "name": "Bad Stage",
                "company": "FailCo",
                "email": "stage@fail.example",
                "deal_value": "20000",
                "deal_stage": "closed_won",
                "last_contact_date": "2026-12-20",
                "do_not_contact": "false",
                "notes": "",
            },
            {
                "id": "lead_dnc",
                "name": "Opted Out",
                "company": "NoContact Inc",
                "email": "dnc@nocontact.example",
                "deal_value": "200000",
                "deal_stage": "negotiation",
                "last_contact_date": "2026-12-24",
                "do_not_contact": "true",
                "notes": "Do not call",
            },
            {
                "id": "lead_suppressed",
                "name": "Suppressed Email",
                "company": "Suppressed Co",
                "email": "suppressed@blocked.example",
                "deal_value": "200000",
                "deal_stage": "negotiation",
                "last_contact_date": "2026-12-24",
                "do_not_contact": "false",
                "notes": "",
            },
        ],
    )

    leads = fetch_leads_from_csv(
        csv_path,
        allowed_dir=tmp_path,
        suppressed_emails={"SUPPRESSED@BLOCKED.EXAMPLE"},
    )
    assert [lead.id for lead in leads] == ["lead_ok_1", "lead_ok_2"]

    # CSV formula injection neutralization
    assert leads[0].notes == "'=CMD|' /C calc'!A0"
    assert leads[1].name == "'+12345"
    assert leads[1].company == "'-Corp"
    assert leads[1].notes == "'@SUM(A1:A10)"

    # Timezone-aware ISO timestamp normalized to UTC date (2026-12-22 23:30-05:00 -> 2026-12-23 UTC)
    assert leads[1].last_contact_date == date(2026, 12, 23)

    # strict=True raises ValueError on first invalid row
    with pytest.raises(ValueError, match="Invalid CRM CSV row"):
        fetch_leads_from_csv(csv_path, allowed_dir=tmp_path, strict=True)


def test_fetch_leads_from_csv_allowed_dir_path_traversal_rejected(
    tmp_path: Path,
) -> None:
    """Verify allowed_dir blocks directory traversal and non-.csv extensions."""
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    outside_csv = _write_csv(tmp_path / "outside.csv", [])
    bad_ext = allowed_dir / "leads.txt"
    bad_ext.write_text("id,name\n", encoding="utf-8")

    with pytest.raises(ValueError, match="escapes allowed directory"):
        fetch_leads_from_csv(outside_csv, allowed_dir=allowed_dir)

    with pytest.raises(ValueError, match="escapes allowed directory"):
        fetch_leads_from_csv("../outside.csv", allowed_dir=allowed_dir)

    with pytest.raises(ValueError, match="Disallowed file suffix"):
        fetch_leads_from_csv(bad_ext, allowed_dir=allowed_dir)


def test_score_lead_and_utc_normalization() -> None:
    """Verify deterministic score formula and UTC normalization of tz-aware datetimes."""
    ref_utc = datetime(2026, 12, 10, 1, 0, 0, tzinfo=UTC)
    # 2026-12-09 20:00 EST == 2026-12-10 01:00 UTC (same UTC day!)
    ref_est = datetime(2026, 12, 9, 20, 0, 0, tzinfo=timezone(timedelta(hours=-5)))

    lead_perfect = Lead(
        id="test_001",
        name="Perfect Lead",
        company="Stripe",
        email="alice@stripe-demo.example",
        deal_value=150000.0,
        deal_stage="negotiation",
        last_contact_date=date(2026, 12, 10),
        notes="High priority",
    )
    assert score_lead(lead_perfect, ref_utc) == 100.0
    assert score_lead(lead_perfect, ref_est) == 100.0

    lead_mid = Lead(
        id="test_002",
        name="Mid Lead",
        company="Mid Corp",
        email="mid@corp.example",
        deal_value=75000.0,
        deal_stage="qualified",
        last_contact_date=date(2026, 11, 30),
        notes=None,
    )
    assert score_lead(lead_mid, ref_utc) == 56.0


def test_rank_leads_validation_filtering_and_serialization() -> None:
    """Verify top_n validation, DNC/suppression filtering, and dict conversion helpers."""
    ref_date = date(2026, 12, 10)
    leads = [
        Lead(
            id="lead_low",
            name="Low Lead",
            company="Low Corp",
            email="low@corp.example",
            deal_value=10000.0,
            deal_stage="prospecting",
            last_contact_date=date(2026, 11, 20),
        ),
        Lead(
            id="lead_high",
            name="High Lead",
            company="High Corp",
            email="high@corp.example",
            deal_value=150000.0,
            deal_stage="negotiation",
            last_contact_date=ref_date,
        ),
        Lead(
            id="lead_mid",
            name="Mid Lead",
            company="Mid Corp",
            email="mid@corp.example",
            deal_value=75000.0,
            deal_stage="proposal",
            last_contact_date=date(2026, 12, 5),
        ),
        Lead(
            id="lead_dnc",
            name="DNC Lead",
            company="Blocked Corp",
            email="dnc@corp.example",
            deal_value=300000.0,
            deal_stage="negotiation",
            last_contact_date=ref_date,
            do_not_contact=True,
        ),
        Lead(
            id="lead_sup",
            name="Suppressed Lead",
            company="Suppressed Corp",
            email="sup@corp.example",
            deal_value=250000.0,
            deal_stage="negotiation",
            last_contact_date=ref_date,
        ),
    ]

    for bad_top_n in (0, -3, True, False):
        with pytest.raises(ValueError, match="top_n must be >= 1"):
            rank_leads(leads, top_n=bad_top_n, ref_date=ref_date)

    ranked = rank_leads(
        leads,
        top_n=2,
        ref_date=ref_date,
        suppressed_emails={"SUP@CORP.EXAMPLE"},
    )
    assert len(ranked) == 2
    assert ranked[0].lead.id == "lead_high"
    assert ranked[0].priority == 1
    assert ranked[1].lead.id == "lead_mid"
    assert ranked[1].priority == 2
    assert ranked[0].score > ranked[1].score
    assert "In final negotiation stage" in ranked[0].score_reason
    assert "In proposal stage" in ranked[1].score_reason

    # Serialization round-trip
    lead_dict = lead_to_dict(ranked[0].lead)
    assert lead_dict["last_contact_date"] == "2026-12-10"
    restored = dict_to_lead(lead_dict)
    assert restored.id == "lead_high"
    assert restored.deal_value == 150000.0

    rl_dict = ranked_lead_to_dict(ranked[0])
    assert rl_dict["priority"] == 1
    assert rl_dict["lead"]["id"] == "lead_high"

    # Invalid stage / deal_value in dict_to_lead
    with pytest.raises(ValueError, match="Invalid deal_stage"):
        dict_to_lead({**lead_dict, "deal_stage": "unknown"})
    with pytest.raises(ValueError, match="deal_value"):
        dict_to_lead({**lead_dict, "deal_value": -5})


@pytest.mark.asyncio
async def test_deterministic_crm_stage_zero_llm_calls(sample_leads_csv: Path) -> None:
    """Verify DeterministicCRMStage executes via ADK Runner with zero LLM calls."""
    telemetry = PipelineTelemetry(run_id="crm_test", sdr_id="sdr_001")
    stage = create_crm_stage(telemetry=telemetry)
    assert isinstance(stage, DeterministicCRMStage)

    session_service = InMemorySessionService()
    await session_service.create_session(
        app_name="crm_test_app",
        user_id="sdr_001",
        session_id="sess_1",
        state={
            "csv_path": str(sample_leads_csv),
            "top_n": 2,
            "suppressed_emails": ["priya@datadog-test.example"],
        },
    )
    runner = Runner(agent=stage, session_service=session_service, app_name="crm_test_app")
    events = [
        ev
        async for ev in runner.run_async(
            user_id="sdr_001",
            session_id="sess_1",
            new_message=types.Content(role="user", parts=[types.Part(text="Rank leads")]),
        )
    ]
    assert len(events) == 1
    assert telemetry.llm_calls == 0
    assert telemetry.total_tokens == 0

    final_sess = await session_service.get_session(
        app_name="crm_test_app", user_id="sdr_001", session_id="sess_1"
    )
    assert final_sess is not None
    crm_out = CRMAgentOutput.model_validate(final_sess.state["ranked_leads"])
    assert len(crm_out.ranked_leads) == 2
    returned_ids = {rl.lead.id for rl in crm_out.ranked_leads}
    assert returned_ids == {"lead_001", "lead_002"}
    assert "lead_003" not in returned_ids
    assert "lead_004" not in returned_ids


@pytest.mark.asyncio
async def test_deterministic_crm_stage_repository_and_error_paths(
    tmp_path: Path,
) -> None:
    """Verify DeterministicCRMStage with injected CRMRepository, invalid top_n, and empty leads."""

    class _FakeRepo:
        def fetch_leads(
            self, *, limit: int | None = None, include_suppressed: bool = False
        ) -> list[dict[str, Any]]:
            return [
                {
                    "id": "repo_001",
                    "name": "Dana Repo",
                    "company": "HashiCorp",
                    "email": "dana@hashicorp-test.example",
                    "deal_value": 120000.0,
                    "deal_stage": "negotiation",
                    "last_contact_date": "2026-12-23",
                }
            ]

    stage = create_crm_stage(crm_repository=_FakeRepo())
    session_service = InMemorySessionService()
    await session_service.create_session(
        app_name="crm_repo_app",
        user_id="sdr_001",
        session_id="sess_repo",
        state={"top_n": 1},
    )
    runner = Runner(agent=stage, session_service=session_service, app_name="crm_repo_app")
    _ = [
        ev
        async for ev in runner.run_async(
            user_id="sdr_001",
            session_id="sess_repo",
            new_message=types.Content(role="user", parts=[types.Part(text="Go")]),
        )
    ]
    sess = await session_service.get_session(
        app_name="crm_repo_app", user_id="sdr_001", session_id="sess_repo"
    )
    assert sess is not None
    assert sess.state["ranked_leads"]["ranked_leads"][0]["lead"]["id"] == "repo_001"

    # Invalid top_n fails fast
    await session_service.create_session(
        app_name="crm_repo_app",
        user_id="sdr_001",
        session_id="sess_bad_n",
        state={"top_n": 0},
    )
    with pytest.raises(ValueError, match="top_n must be >= 1"):
        async for _ in runner.run_async(
            user_id="sdr_001",
            session_id="sess_bad_n",
            new_message=types.Content(role="user", parts=[types.Part(text="Go")]),
        ):
            pass

    # Empty eligible leads raises ValueError
    empty_csv = _write_csv(tmp_path / "empty.csv", [])
    empty_stage = create_crm_stage(csv_path=str(empty_csv), top_n=2)
    await session_service.create_session(
        app_name="crm_repo_app",
        user_id="sdr_001",
        session_id="sess_empty",
        state={},
    )
    empty_runner = Runner(
        agent=empty_stage, session_service=session_service, app_name="crm_repo_app"
    )
    with pytest.raises(ValueError, match="0 eligible leads"):
        async for _ in empty_runner.run_async(
            user_id="sdr_001",
            session_id="sess_empty",
            new_message=types.Content(role="user", parts=[types.Part(text="Go")]),
        ):
            pass


def test_create_crm_agent_default_and_legacy_instruction() -> None:
    """Verify create_crm_agent defaults to DeterministicCRMStage and supports legacy MCP mode."""
    stage, ts = create_crm_agent(use_mcp=False)
    assert isinstance(stage, DeterministicCRMStage)
    assert ts is None

    fake_ts = MagicMock()
    legacy_agent, returned_ts = create_crm_agent(toolset=fake_ts)
    assert isinstance(legacy_agent, LlmAgent)
    assert returned_ts is fake_ts

    ro_ctx = MagicMock()
    ro_ctx.state = {"csv_path": "data/mock_crm.csv", "top_n": 3}
    instruction = _build_legacy_crm_instruction(ro_ctx)
    assert "fetch_and_rank_leads" in instruction
    assert json.dumps("data/mock_crm.csv") in instruction
    assert LegacyLead is Lead
    assert LegacyRankedLead is not None
    assert LegacyCompanyResearch is not None


@pytest.mark.asyncio
async def test_deterministic_crm_stage_db_backend_fallback(
    db_session: Session, sample_leads_csv: Path
) -> None:
    """Verify DeterministicCRMStage fetches from PostgresCRMRepository when no csv_path is set."""
    repo = PostgresCRMRepository(db_session)
    repo.import_csv_bytes(sample_leads_csv.read_bytes())

    stage = create_crm_stage(db_session=db_session)
    session_service = InMemorySessionService()
    await session_service.create_session(
        app_name="crm_db_app",
        user_id="sdr_001",
        session_id="sess_db",
        state={"top_n": 2, "crm_backend": "postgres"},
    )
    runner = Runner(agent=stage, session_service=session_service, app_name="crm_db_app")
    _ = [
        ev
        async for ev in runner.run_async(
            user_id="sdr_001",
            session_id="sess_db",
            new_message=types.Content(role="user", parts=[types.Part(text="Rank")]),
        )
    ]
    sess = await session_service.get_session(
        app_name="crm_db_app", user_id="sdr_001", session_id="sess_db"
    )
    assert sess is not None
    assert len(sess.state["ranked_leads"]["ranked_leads"]) == 2
