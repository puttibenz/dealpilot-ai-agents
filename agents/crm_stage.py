"""
Deterministic CRM Stage — Stage 1 (Zero LLM Calls)
Fetches CRM leads via CRMRepository or CSV with suppression filtering,
deterministically scores & ranks top-N leads, validates CRMAgentOutput,
and commits `state["ranked_leads"]` via ADK EventActions.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import AsyncGenerator
from typing import Any

from google.adk.agents import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types

from agents.callbacks import PipelineTelemetry
from config import get_settings
from models.schemas import CRMAgentOutput, Lead
from tools.crm_tools import dict_to_lead, fetch_leads_from_csv, rank_leads
from utils.logging import log_info, log_warning


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _coerce_leads(raw_leads: Any) -> list[Lead]:
    leads: list[Lead] = []
    for item in raw_leads or []:
        if isinstance(item, Lead):
            leads.append(item)
        elif isinstance(item, dict):
            leads.append(dict_to_lead(item))
        elif hasattr(item, "model_dump"):
            leads.append(Lead.model_validate(item.model_dump(mode="json")))
        else:
            leads.append(Lead.model_validate(item))
    return leads


class DeterministicCRMStage(BaseAgent):
    """
    Zero-LLM ADK BaseAgent performing deterministic CRM retrieval, suppression
    filtering, lead scoring, and CRMAgentOutput validation.
    """

    name: str = "crm_agent"
    description: str = "Deterministic CRM lead ingestion, suppression filtering, and priority ranking stage (zero LLM calls)."
    db_session: Any = None
    crm_repository: Any = None
    csv_path: str | None = None
    top_n: int | None = None

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        settings = get_settings()
        state = ctx.session.state if ctx.session is not None else {}

        raw_top_n: Any = (
            state.get("top_n")
            if state.get("top_n") is not None
            else (self.top_n if self.top_n is not None else settings.default_top_n)
        )
        if isinstance(raw_top_n, bool) or raw_top_n is None:
            raise ValueError(f"top_n must be an integer >= 1 (got {raw_top_n!r}).")
        try:
            top_n = int(raw_top_n)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid top_n value: {raw_top_n!r}") from exc
        if top_n < 1:
            raise ValueError(f"top_n must be >= 1 (got {top_n}).")

        explicit_csv_path = state.get("csv_path") or self.csv_path
        crm_backend = str(state.get("crm_backend") or settings.crm_backend).strip().lower()

        raw_suppressed = state.get("suppressed_emails") or []
        suppressed_emails = {
            str(email).strip().lower()
            for email in raw_suppressed
            if isinstance(email, str) and email.strip()
        }

        fetch_limit = max(200, top_n * 10)
        leads: list[Lead]

        if self.crm_repository is not None:
            raw_fetched = await _maybe_await(
                self.crm_repository.fetch_leads(
                    limit=fetch_limit,
                    include_suppressed=False,
                )
            )
            leads = _coerce_leads(raw_fetched)
        elif explicit_csv_path or crm_backend == "csv":
            resolved_csv = str(explicit_csv_path or settings.crm_csv_path)
            leads = await asyncio.to_thread(
                fetch_leads_from_csv,
                resolved_csv,
                suppressed_emails=suppressed_emails,
            )
        else:
            leads = await self._fetch_via_crm_repository(
                settings=settings,
                fetch_limit=fetch_limit,
                suppressed_emails=suppressed_emails,
            )

        ranked = rank_leads(
            leads,
            top_n=top_n,
            suppressed_emails=suppressed_emails,
        )
        if not ranked:
            raise ValueError(
                "CRM stage failed: 0 eligible leads remain after validation and suppression filtering."
            )

        output = CRMAgentOutput(ranked_leads=ranked)
        payload = output.model_dump(mode="json")

        log_info(
            "DeterministicCRMStage ranked %d lead(s) (top_n=%d, zero LLM calls).",
            len(ranked),
            top_n,
        )

        yield Event(
            invocation_id=ctx.invocation_id,
            author=self.name,
            actions=EventActions(state_delta={"ranked_leads": payload}),
            content=types.Content(
                role="model",
                parts=[types.Part(text=json.dumps(payload, ensure_ascii=False))],
            ),
        )

    async def _fetch_via_crm_repository(
        self,
        *,
        settings: Any,
        fetch_limit: int,
        suppressed_emails: set[str],
    ) -> list[Lead]:
        try:
            from services.crm_repository import get_crm_repository
        except ImportError:
            log_warning("services.crm_repository unavailable; falling back to configured CRM CSV.")
            return await asyncio.to_thread(
                fetch_leads_from_csv,
                settings.crm_csv_path,
                suppressed_emails=suppressed_emails,
            )

        repo = get_crm_repository(
            settings,
            session=self.db_session,
            csv_path=None,
        )
        raw_fetched = await _maybe_await(
            repo.fetch_leads(limit=fetch_limit, include_suppressed=False)
        )
        return _coerce_leads(raw_fetched)


def create_crm_stage(
    *,
    db_session: Any = None,
    crm_repository: Any = None,
    csv_path: str | None = None,
    top_n: int | None = None,
    telemetry: PipelineTelemetry | None = None,
) -> DeterministicCRMStage:
    """Create a zero-LLM DeterministicCRMStage with optional telemetry callbacks."""
    return DeterministicCRMStage(
        db_session=db_session,
        crm_repository=crm_repository,
        csv_path=csv_path,
        top_n=top_n,
        before_agent_callback=(telemetry.before_agent_callback if telemetry is not None else None),
        after_agent_callback=(telemetry.after_agent_callback if telemetry is not None else None),
    )


__all__ = [
    "DeterministicCRMStage",
    "create_crm_stage",
]
