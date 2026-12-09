"""
Style-Matching Evaluator — LLM-as-a-Judge (Live Mode) & Deterministic Rubric Judge (Mock Mode)
plus Cross-Persona Differentiation Check (sdr_001 vs sdr_002).
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List

from google import genai
from google.genai import types
from pydantic import BaseModel, Field


class StyleJudgeResult(BaseModel):
    tone_alignment: int = Field(ge=1, le=5)
    greeting_signoff_fidelity: int = Field(ge=1, le=5)
    personalization_grounding: int = Field(ge=1, le=5)
    cta_clarity: int = Field(ge=1, le=5)
    overall_score: float = Field(ge=1.0, le=5.0)
    reasoning: str


class PersonaDifferentiationResult(BaseModel):
    is_distinct: bool
    lexical_overlap_ratio: float
    style_signals: Dict[str, Any]
    reasoning: str


def evaluate_style_live(
    draft: Dict[str, Any],
    sdr_profile: Dict[str, Any],
    company_research: Dict[str, Any],
    judge_model: str = "gemini-3.5-flash-lite",
    api_key: str = "",
) -> StyleJudgeResult:
    """Score a generated email draft against the SDR persona and research context using Gemini Judge."""
    resolved_key = (
        api_key
        or os.getenv("GEMINI_API_KEY", "").strip()
        or os.getenv("GOOGLE_API_KEY", "").strip()
    )
    if not resolved_key:
        raise RuntimeError("GOOGLE_API_KEY or GEMINI_API_KEY is required for live LLM-as-a-Judge evaluation.")

    client = genai.Client(
        api_key=resolved_key,
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(
                attempts=6,
                initial_delay=1.5,
                max_delay=20.0,
                exp_base=2.0,
                http_status_codes=[429, 500, 502, 503, 504],
            )
        ),
    )

    prompt = f"""You are a strict B2B Sales Quality Judge. Evaluate the generated email draft on a 1-5 scale for each criterion:
1. tone_alignment (1-5): Does the tone match the SDR persona description and few-shot examples?
2. greeting_signoff_fidelity (1-5): Does it use the persona's greeting and sign-off convention?
3. personalization_grounding (1-5): Is the email specifically grounded in the provided Company Research without inventing fake claims?
4. cta_clarity (1-5): Does it end with a single clear, low-friction Call-to-Action?
Compute overall_score as the exact average of the 4 integer scores, and provide concise reasoning.

--- SDR Profile ---
SDR Name: {sdr_profile.get("sdr_name")}
Style Description: {sdr_profile.get("style_description")}
Few-Shot Examples:
{json.dumps(sdr_profile.get("past_emails", []), ensure_ascii=False, indent=2)}

--- Company Research Ground Truth ---
{json.dumps(company_research, ensure_ascii=False, indent=2)}

--- Candidate Email Draft ---
{json.dumps(draft, ensure_ascii=False, indent=2)}
"""
    response = client.models.generate_content(
        model=judge_model,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0.0,
            response_mime_type="application/json",
            response_schema=StyleJudgeResult,
        ),
    )
    parsed = StyleJudgeResult.model_validate_json(response.text)
    avg = round(
        (
            parsed.tone_alignment
            + parsed.greeting_signoff_fidelity
            + parsed.personalization_grounding
            + parsed.cta_clarity
        )
        / 4.0,
        2,
    )
    parsed.overall_score = avg
    return parsed


def evaluate_style_deterministic(
    draft: Dict[str, Any],
    sdr_profile: Dict[str, Any],
    company_research: Dict[str, Any],
) -> StyleJudgeResult:
    """
    Offline deterministic rubric evaluator mirroring the 4 LLM-as-a-Judge dimensions
    for --mode mock / CI testing.
    """
    sdr_id = sdr_profile.get("sdr_id", "sdr_001")
    body = str(draft.get("body", ""))
    body_lower = body.lower()

    # 1. Greeting & sign-off fidelity
    if sdr_id == "sdr_002":
        has_greeting = body.lstrip().startswith("Hi ")
        has_signoff = any(s in body_lower for s in ("talk soon", "thanks,"))
    else:
        has_greeting = body.lstrip().startswith("Dear ")
        has_signoff = any(s in body_lower for s in ("best regards", "respectfully yours"))

    greeting_score = 5 if (has_greeting and has_signoff) else (3 if (has_greeting or has_signoff) else 1)

    # 2. Tone alignment
    has_metrics = bool(re.search(r"\d+%|roi|overhead|slas|benchmark", body_lower))
    word_count = len(body.split())
    if sdr_id == "sdr_002":
        tone_score = 5 if (word_count <= 110 and not has_greeting is False and "dear " not in body_lower) else 4
    else:
        tone_score = 5 if (has_metrics and word_count <= 145) else 4

    # 3. Personalization grounding (checks overlap with research news / pain points / company name)
    company = str(draft.get("company", "")).lower()
    news_tokens = set(
        re.findall(
            r"[a-z]{4,}",
            " ".join(
                company_research.get("recent_news", [])
                + company_research.get("pain_points", [])
            ).lower(),
        )
    )
    body_tokens = set(re.findall(r"[a-z]{4,}", body_lower))
    overlap = len(news_tokens & body_tokens)
    grounding_score = 5 if (company in body_lower and overlap >= 3) else (4 if company in body_lower else 2)

    # 4. CTA clarity
    has_cta = "?" in body and any(
        kw in body_lower for kw in ("call", "chat", "minute", "available", "meet", "thursday", "week")
    )
    cta_score = 5 if has_cta else 2

    overall = round((tone_score + greeting_score + grounding_score + cta_score) / 4.0, 2)
    return StyleJudgeResult(
        tone_alignment=tone_score,
        greeting_signoff_fidelity=greeting_score,
        personalization_grounding=grounding_score,
        cta_clarity=cta_score,
        overall_score=overall,
        reasoning=(
            f"Deterministic rubric check for {sdr_id}: greeting_signoff={greeting_score}/5, "
            f"tone={tone_score}/5, grounding={grounding_score}/5 (overlap={overlap}), cta={cta_score}/5."
        ),
    )


def evaluate_persona_differentiation(
    drafts_by_persona: Dict[str, List[Dict[str, Any]]]
) -> PersonaDifferentiationResult:
    """
    Compare drafts between sdr_001 (Somchai) and sdr_002 (Kevin) on matching companies
    to verify strong cross-persona differentiation.
    """
    d1_list = drafts_by_persona.get("sdr_001", [])
    d2_list = drafts_by_persona.get("sdr_002", [])

    if not d1_list or not d2_list:
        return PersonaDifferentiationResult(
            is_distinct=False,
            lexical_overlap_ratio=1.0,
            style_signals={},
            reasoning="Both sdr_001 and sdr_002 drafts are required to measure differentiation.",
        )

    d2_by_company = {str(d.get("company", "")).lower(): d for d in d2_list}
    jaccard_scores: List[float] = []
    somchai_dear = 0
    kevin_hi = 0

    for d1 in d1_list:
        comp = str(d1.get("company", "")).lower()
        d2 = d2_by_company.get(comp)
        if not d2:
            continue
        b1 = str(d1.get("body", ""))
        b2 = str(d2.get("body", ""))
        if b1.lstrip().startswith("Dear "):
            somchai_dear += 1
        if b2.lstrip().startswith("Hi "):
            kevin_hi += 1

        t1 = set(re.findall(r"[a-z]+", b1.lower()))
        t2 = set(re.findall(r"[a-z]+", b2.lower()))
        union = t1 | t2
        jaccard_scores.append(len(t1 & t2) / max(1, len(union)))

    mean_overlap = round(sum(jaccard_scores) / max(1, len(jaccard_scores)), 3)
    is_distinct = bool(jaccard_scores) and mean_overlap < 0.70 and somchai_dear > 0 and kevin_hi > 0

    return PersonaDifferentiationResult(
        is_distinct=is_distinct,
        lexical_overlap_ratio=mean_overlap,
        style_signals={
            "compared_leads": len(jaccard_scores),
            "sdr_001_dear_greetings": somchai_dear,
            "sdr_002_hi_greetings": kevin_hi,
        },
        reasoning=(
            f"Mean Jaccard lexical overlap={mean_overlap:.3f} across {len(jaccard_scores)} matching leads; "
            f"sdr_001 'Dear'={somchai_dear}, sdr_002 'Hi'={kevin_hi}."
        ),
    )
