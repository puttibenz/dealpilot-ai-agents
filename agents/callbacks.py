"""
Pipeline Telemetry, Runtime Budget Guards, OpenTelemetry Spans, Shared State Helpers,
and Post-Generation Writer Guardrail Callbacks for DealPilot.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from typing import Any

from opentelemetry import trace
from pydantic import BaseModel

from config import Settings, get_settings
from models.schemas import (
    BudgetExceededError,
    CRMAgentOutput,
    RunMetrics,
    WriterAgentOutput,
)
from utils.logging import log_warning, set_log_context

_TRACER = trace.get_tracer("dealpilot")

_PCT_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*%")

_INTERNAL_LEAK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:internal\s+note|do\s+not\s+share|confidential\s+note|crm\s+note|"
        r"private\s+note|for\s+internal\s+use\s+only|do\s+not\s+mention|internal\s+only)\b",
        flags=re.IGNORECASE,
    ),
)

_SENSITIVE_NOTE_MARKERS: tuple[str, ...] = (
    "internal",
    "confidential",
    "do not share",
    "do not mention",
    "discount floor",
    "pricing floor",
    "churn risk",
    "budget cap",
    "secret",
    "private",
    "margin",
)


def safe_state_dict(state: Any, key: str) -> Any:
    """
    Safely read a key from an ADK session/callback state mapping, decoding JSON strings
    and converting Pydantic BaseModel instances to plain JSON-compatible structures.
    """
    if state is None:
        return None
    if hasattr(state, "get"):
        val = state.get(key)
    elif isinstance(state, dict):
        val = state.get(key)
    else:
        return None

    if isinstance(val, BaseModel):
        return val.model_dump(mode="json")

    if isinstance(val, str):
        stripped = val.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                return val
    return val


def _extract_percentages(text: str) -> set[str]:
    """Extract normalized percentage tokens like '30%' or '12.5%' from text."""
    if not text:
        return set()
    return {f"{m.group(1)}%" for m in _PCT_RE.finditer(text)}


def _collect_strings(obj: Any) -> list[str]:
    """Recursively collect all string leaf values from nested dicts/lists."""
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, BaseModel):
        out.extend(_collect_strings(obj.model_dump(mode="json")))
    elif isinstance(obj, dict):
        for val in obj.values():
            out.extend(_collect_strings(val))
    elif isinstance(obj, (list, tuple, set)):
        for item in obj:
            out.extend(_collect_strings(item))
    return out


class PipelineTelemetry:
    """
    Tracks monotonic per-agent wall-clock latency, OpenTelemetry spans, token counts,
    estimated USD cost, LLM call counts, prompt hashes, guardrail warnings, and enforces
    runtime LLM call and USD cost budgets via ADK callbacks.
    """

    def __init__(
        self,
        *,
        run_id: str = "",
        sdr_id: str = "",
        model_name: str | None = None,
        max_llm_calls: int | None = None,
        max_run_cost_usd: float | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self.run_id = run_id
        self.sdr_id = sdr_id
        self.model_name = (model_name or self._settings.adk_model).strip()
        self.max_llm_calls = (
            max_llm_calls if max_llm_calls is not None else self._settings.max_llm_calls
        )
        self.max_run_cost_usd = (
            max_run_cost_usd if max_run_cost_usd is not None else self._settings.max_run_cost_usd
        )

        self._pipeline_started: float | None = None
        self._pipeline_finished: float | None = None
        self._agent_started: dict[str, float] = {}
        self._active_spans: dict[str, Any] = {}
        self._last_requested_model: dict[str, str] = {}

        self.agent_latencies_seconds: dict[str, float] = {}
        self.agent_usage: dict[str, dict[str, Any]] = {}
        self.prompt_tokens: int = 0
        self.candidates_tokens: int = 0
        self.total_tokens: int = 0
        self.estimated_cost_usd: float = 0.0
        self.llm_calls: int = 0
        self.prompt_hashes: dict[str, str] = {}
        self.guardrail_warnings: list[str] = []
        self.trace_id: str = ""

    def _ensure_agent_slot(self, agent_name: str) -> dict[str, Any]:
        slot = self.agent_usage.get(agent_name)
        if slot is None:
            slot = {
                "agent_name": agent_name,
                "latency_ms": 0.0,
                "prompt_tokens": 0,
                "candidates_tokens": 0,
                "total_tokens": 0,
                "estimated_cost_usd": 0.0,
                "llm_calls": 0,
                "mcp_tool_calls": 0,
                "mcp_tool_names": [],
            }
            self.agent_usage[agent_name] = slot
        return slot

    def record_prompt_hash(self, prompt_name: str, sha256: str) -> None:
        """Record a prompt template's SHA-256 digest for run reproducibility."""
        if prompt_name and sha256:
            self.prompt_hashes[prompt_name] = sha256

    def record_warning(self, message: str) -> None:
        """Record a guardrail or telemetry warning."""
        if message:
            self.guardrail_warnings.append(message)

    def record_tool_call(self, agent_name: str, tool_name: str) -> None:
        """Increment tool call metrics for an agent."""
        slot = self._ensure_agent_slot(agent_name)
        slot["mcp_tool_calls"] = int(slot.get("mcp_tool_calls", 0)) + 1
        names = slot.setdefault("mcp_tool_names", [])
        if isinstance(names, list) and tool_name:
            names.append(tool_name)

    def before_agent_callback(self, callback_context: Any) -> None:
        """Start monotonic wall-clock timer and OpenTelemetry span for an agent."""
        agent_name = str(getattr(callback_context, "agent_name", "") or "unknown_agent")
        now = time.perf_counter()
        if self._pipeline_started is None:
            self._pipeline_started = now
        self._agent_started[agent_name] = now
        self._ensure_agent_slot(agent_name)

        span = _TRACER.start_span(f"dealpilot.agent.{agent_name}")
        span.set_attribute("dealpilot.run_id", self.run_id)
        span.set_attribute("dealpilot.sdr_id", self.sdr_id)
        span.set_attribute("dealpilot.agent", agent_name)
        self._active_spans[agent_name] = span

        try:
            span_ctx = span.get_span_context()
            raw_trace_id = int(span_ctx.trace_id) if span_ctx is not None else 0
            if raw_trace_id:
                self.trace_id = f"{raw_trace_id:032x}"
                set_log_context(trace_id=self.trace_id)
        except Exception as exc:
            log_warning("Could not extract trace_id from OTel span: %s", exc)

        set_log_context(agent=agent_name)
        return None

    def after_agent_callback(self, callback_context: Any) -> None:
        """Stop monotonic wall-clock timer and close OpenTelemetry span for an agent."""
        agent_name = str(getattr(callback_context, "agent_name", "") or "unknown_agent")
        now = time.perf_counter()
        self._pipeline_finished = now

        started = self._agent_started.pop(agent_name, None)
        slot = self._ensure_agent_slot(agent_name)
        if started is not None:
            elapsed_s = max(0.0, now - started)
            total_s = round(self.agent_latencies_seconds.get(agent_name, 0.0) + elapsed_s, 6)
            self.agent_latencies_seconds[agent_name] = total_s
            slot["latency_ms"] = round(total_s * 1000.0, 2)

        span = self._active_spans.pop(agent_name, None)
        if span is not None:
            try:
                span.set_attribute("dealpilot.latency_ms", float(slot["latency_ms"]))
                span.set_attribute("dealpilot.prompt_tokens", int(slot["prompt_tokens"]))
                span.set_attribute("dealpilot.candidates_tokens", int(slot["candidates_tokens"]))
                span.set_attribute(
                    "dealpilot.estimated_cost_usd", float(slot["estimated_cost_usd"])
                )
                span.set_attribute("dealpilot.llm_calls", int(slot["llm_calls"]))
            finally:
                span.end()

        set_log_context(agent=None)
        return None

    def before_model_callback(self, callback_context: Any, llm_request: Any) -> None:
        """Enforce runtime LLM call count and USD cost budgets prior to model invocation."""
        if self.llm_calls >= self.max_llm_calls:
            raise BudgetExceededError(
                f"LLM call budget exceeded ({self.llm_calls}/{self.max_llm_calls} calls)."
            )
        if self.estimated_cost_usd >= self.max_run_cost_usd:
            raise BudgetExceededError(
                f"Run cost budget exceeded (${self.estimated_cost_usd:.6f} >= "
                f"${self.max_run_cost_usd:.6f})."
            )

        agent_name = str(getattr(callback_context, "agent_name", "") or "unknown_agent")
        req_model = getattr(llm_request, "model", None)
        if isinstance(req_model, str) and req_model.strip():
            self._last_requested_model[agent_name] = req_model.strip()
        return None

    def after_model_callback(self, callback_context: Any, llm_response: Any) -> None:
        """
        Record prompt/candidate tokens and estimated USD cost for finalized LLM responses,
        strictly ignoring streaming partial chunks, and enforce budget limits immediately.
        """
        if getattr(llm_response, "partial", False):
            return None

        agent_name = str(getattr(callback_context, "agent_name", "") or "unknown_agent")
        slot = self._ensure_agent_slot(agent_name)

        usage = getattr(llm_response, "usage_metadata", None)
        p_tok = int(getattr(usage, "prompt_token_count", 0) or 0) if usage else 0
        c_tok = int(getattr(usage, "candidates_token_count", 0) or 0) if usage else 0
        t_tok = int(getattr(usage, "total_token_count", 0) or (p_tok + c_tok)) if usage else 0

        model_used = (
            str(getattr(llm_response, "model_version", "") or "").strip()
            or self._last_requested_model.get(agent_name, "")
            or self.model_name
        )
        call_cost = self._settings.estimate_cost_usd(model_used, p_tok, c_tok)

        self.llm_calls += 1
        self.prompt_tokens += p_tok
        self.candidates_tokens += c_tok
        self.total_tokens += t_tok
        self.estimated_cost_usd = round(self.estimated_cost_usd + call_cost, 6)

        slot["llm_calls"] = int(slot.get("llm_calls", 0)) + 1
        slot["prompt_tokens"] = int(slot.get("prompt_tokens", 0)) + p_tok
        slot["candidates_tokens"] = int(slot.get("candidates_tokens", 0)) + c_tok
        slot["total_tokens"] = int(slot.get("total_tokens", 0)) + t_tok
        slot["estimated_cost_usd"] = round(
            float(slot.get("estimated_cost_usd", 0.0)) + call_cost, 6
        )

        if self.llm_calls > self.max_llm_calls:
            raise BudgetExceededError(
                f"LLM call budget exceeded ({self.llm_calls}/{self.max_llm_calls} calls)."
            )
        if self.estimated_cost_usd > self.max_run_cost_usd:
            raise BudgetExceededError(
                f"Run cost budget exceeded (${self.estimated_cost_usd:.6f} > "
                f"${self.max_run_cost_usd:.6f})."
            )
        return None

    def finish_all_spans(self, *, error: BaseException | None = None) -> None:
        """Close any remaining active spans and finalize wall-clock timers on error/exit."""
        now = time.perf_counter()
        if self._pipeline_started is not None:
            self._pipeline_finished = now

        for agent_name, started in list(self._agent_started.items()):
            elapsed_s = max(0.0, now - started)
            total_s = round(self.agent_latencies_seconds.get(agent_name, 0.0) + elapsed_s, 6)
            self.agent_latencies_seconds[agent_name] = total_s
            slot = self._ensure_agent_slot(agent_name)
            slot["latency_ms"] = round(total_s * 1000.0, 2)
        self._agent_started.clear()

        for _agent_name, span in list(self._active_spans.items()):
            try:
                if error is not None and hasattr(span, "record_exception"):
                    span.record_exception(error)
            finally:
                span.end()
        self._active_spans.clear()
        set_log_context(agent=None)

    @property
    def total_latency_seconds(self) -> float:
        if self._pipeline_started is None:
            return round(sum(self.agent_latencies_seconds.values()), 6)
        end = (
            self._pipeline_finished if self._pipeline_finished is not None else time.perf_counter()
        )
        return round(max(0.0, end - self._pipeline_started), 6)

    def to_run_metrics(self) -> RunMetrics:
        """Export a validated RunMetrics object free of raw prospect PII."""
        return RunMetrics(
            run_id=self.run_id or "local",
            sdr_id=self.sdr_id or self._settings.default_sdr_id,
            total_latency_seconds=self.total_latency_seconds,
            agent_latencies_seconds=dict(self.agent_latencies_seconds),
            prompt_tokens=self.prompt_tokens,
            candidates_tokens=self.candidates_tokens,
            total_tokens=self.total_tokens,
            estimated_cost_usd=round(self.estimated_cost_usd, 6),
            prompt_hashes=dict(self.prompt_hashes),
            agent_usage={k: dict(v) for k, v in self.agent_usage.items()},
        )

    def to_summary_dict(self) -> dict[str, Any]:
        """Export redacted telemetry dictionary compatible with CLI, worker, and eval."""
        total_s = self.total_latency_seconds
        return {
            "total_latency_ms": round(total_s * 1000.0, 2),
            "total_latency_seconds": total_s,
            "prompt_tokens": self.prompt_tokens,
            "candidates_tokens": self.candidates_tokens,
            "total_tokens": self.total_tokens,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "llm_calls": self.llm_calls,
            "prompt_hashes": dict(self.prompt_hashes),
            "guardrail_warnings": list(self.guardrail_warnings),
            "trace_id": self.trace_id,
            "agents": {k: dict(v) for k, v in self.agent_usage.items()},
        }


def _detect_leaked_internal_notes(
    *,
    draft_subject: str,
    draft_body: str,
    lead_notes: str | None,
) -> str | None:
    """Return a descriptive reason if internal CRM notes leaked into email subject/body."""
    combined = f"{draft_subject}\n{draft_body}"
    for pattern in _INTERNAL_LEAK_PATTERNS:
        match = pattern.search(combined)
        if match:
            return f"explicit internal marker '{match.group(0)}' detected in email content"

    if not lead_notes or not lead_notes.strip():
        return None

    notes_clean = lead_notes.strip()
    combined_lower = combined.lower()
    notes_lower = notes_clean.lower()

    # Reject verbatim copy of substantial internal CRM notes (>= 24 chars)
    if len(notes_lower) >= 24 and notes_lower in combined_lower:
        return "verbatim CRM internal notes leaked into email body/subject"

    # Reject any sensitive clause inside notes that leaks into the draft
    if any(marker in notes_lower for marker in _SENSITIVE_NOTE_MARKERS):
        segments = re.split(r"[.;\n]+", notes_clean)
        for seg in segments:
            seg_clean = seg.strip().lower()
            if len(seg_clean) >= 12 and seg_clean in combined_lower:
                return "sensitive CRM note clause leaked into email body/subject"

    return None


def validate_writer_output(
    writer_output_raw: Any,
    ranked_leads_raw: Any,
    company_research_raw: Any,
    sdr_profile_raw: Any,
    *,
    telemetry: PipelineTelemetry | None = None,
    reject_ungrounded_roi: bool = False,
) -> list[str]:
    """
    Validate WriterAgentOutput post-generation:
    - Enforces valid WriterAgentOutput schema, subject <= 60 chars, body <= 150 words.
    - Enforces strict 1:1 lead_id coverage against ranked_leads.
    - Detects ungrounded ROI `%` figures not present in approved_value_props or company_research.
    - Flags and rejects leaked internal CRM notes.
    """
    if writer_output_raw is None:
        raise ValueError("Writer guardrail failed: email_drafts output is missing.")

    writer_out = WriterAgentOutput.model_validate(writer_output_raw)

    # Extract ranked leads map
    lead_by_id: dict[str, dict[str, Any]] = {}
    if ranked_leads_raw is not None:
        try:
            crm_out = CRMAgentOutput.model_validate(ranked_leads_raw)
            for rl in crm_out.ranked_leads:
                lead_by_id[rl.lead.id.strip()] = rl.lead.model_dump(mode="json")
        except Exception:
            if isinstance(ranked_leads_raw, dict):
                for item in ranked_leads_raw.get("ranked_leads", []) or []:
                    lead = item.get("lead", {}) if isinstance(item, dict) else {}
                    lid = str(lead.get("id", "")).strip()
                    if lid:
                        lead_by_id[lid] = lead

    if not lead_by_id:
        raise ValueError(
            "Writer guardrail failed: ranked_leads is empty or missing for 1:1 coverage check."
        )

    draft_ids = [d.lead_id.strip() for d in writer_out.drafts]
    if len(draft_ids) != len(set(draft_ids)):
        raise ValueError(
            f"Writer guardrail failed: duplicate lead_id entries in drafts: {draft_ids}"
        )

    expected_ids = set(lead_by_id.keys())
    actual_ids = set(draft_ids)
    missing_ids = sorted(expected_ids - actual_ids)
    extra_ids = sorted(actual_ids - expected_ids)
    if missing_ids or extra_ids:
        raise ValueError(
            f"Writer guardrail failed: 1:1 lead_id coverage mismatch "
            f"(missing={missing_ids}, unexpected={extra_ids})."
        )

    # Collect grounded percentage tokens from approved_value_props + company_research
    approved_props = (
        sdr_profile_raw.get("approved_value_props", []) if isinstance(sdr_profile_raw, dict) else []
    )
    grounded_texts = _collect_strings(approved_props) + _collect_strings(company_research_raw)
    grounded_pcts: set[str] = set()
    for text in grounded_texts:
        grounded_pcts.update(_extract_percentages(text))

    warnings: list[str] = []

    for draft in writer_out.drafts:
        if len(draft.subject) > 60:
            raise ValueError(
                f"Writer guardrail failed: subject for lead '{draft.lead_id}' "
                f"exceeds 60 characters ({len(draft.subject)})."
            )
        word_count = len(draft.body.split())
        if word_count > 150:
            raise ValueError(
                f"Writer guardrail failed: body for lead '{draft.lead_id}' "
                f"exceeds 150 words ({word_count})."
            )

        draft_pcts = _extract_percentages(f"{draft.subject}\n{draft.opening_hook}\n{draft.body}")
        ungrounded = sorted(draft_pcts - grounded_pcts)
        if ungrounded:
            warning_msg = (
                f"Ungrounded ROI percentage(s) {ungrounded} detected in email draft "
                f"for lead '{draft.lead_id}' ({draft.company})."
            )
            warnings.append(warning_msg)
            log_warning("%s", warning_msg)
            if telemetry is not None:
                telemetry.record_warning(warning_msg)
            if reject_ungrounded_roi:
                raise ValueError(f"Writer guardrail rejected draft: {warning_msg}")

        lead_dict = lead_by_id.get(draft.lead_id.strip(), {})
        leak_reason = _detect_leaked_internal_notes(
            draft_subject=draft.subject,
            draft_body=draft.body,
            lead_notes=lead_dict.get("notes"),
        )
        if leak_reason is not None:
            leak_msg = (
                f"Leaked internal CRM note detected in draft for lead "
                f"'{draft.lead_id}' ({draft.company}): {leak_reason}."
            )
            warnings.append(leak_msg)
            log_warning("%s", leak_msg)
            if telemetry is not None:
                telemetry.record_warning(leak_msg)
            raise ValueError(f"Writer guardrail rejected draft: {leak_msg}")

    return warnings


def make_writer_guardrail_callback(
    *,
    telemetry: PipelineTelemetry | None = None,
    reject_ungrounded_roi: bool = False,
) -> Callable[[Any], None]:
    """Create an ADK after_agent_callback enforcing WriterAgentOutput guardrails."""

    def _callback(callback_context: Any) -> None:
        state = getattr(callback_context, "state", None)
        writer_output = safe_state_dict(state, "email_drafts")
        ranked_leads = safe_state_dict(state, "ranked_leads")
        company_research = safe_state_dict(state, "company_research")
        sdr_profile = safe_state_dict(state, "sdr_profile")

        warnings = validate_writer_output(
            writer_output,
            ranked_leads,
            company_research,
            sdr_profile,
            telemetry=telemetry,
            reject_ungrounded_roi=reject_ungrounded_roi,
        )
        if state is not None and warnings:
            existing = safe_state_dict(state, "guardrail_warnings")
            merged = list(existing) if isinstance(existing, list) else []
            merged.extend(warnings)
            state["guardrail_warnings"] = merged
        return None

    return _callback


def writer_guardrail_callback(callback_context: Any) -> None:
    """Default ADK after_agent_callback enforcing WriterAgentOutput guardrails."""
    _default_cb = make_writer_guardrail_callback()
    return _default_cb(callback_context)


__all__ = [
    "PipelineTelemetry",
    "make_writer_guardrail_callback",
    "safe_state_dict",
    "validate_writer_output",
    "writer_guardrail_callback",
]
