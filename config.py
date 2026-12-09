"""
Centralized configuration for DealPilot AI Agents.
Single source of truth for LLM models, MCP modes, security flags, and pricing.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field

from security.secret_manager import get_secret

PROJECT_ROOT = Path(__file__).resolve().parent


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int) -> int:
    if value is None or not value.strip():
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _parse_float(value: str | None, default: float) -> float:
    if value is None or not value.strip():
        return default
    try:
        return float(value)
    except ValueError:
        return default


DEFAULT_MODEL_PRICING_USD_PER_1M: dict[str, dict[str, float]] = {
    "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50},
    "gemini-3.6-flash": {"input": 0.75, "output": 3.75},
    "gemini-4-hydrogen": {"input": 1.50, "output": 7.50},
    "gemini-2.5-flash": {"input": 0.15, "output": 0.60},
    "gemini-2.5-flash-lite": {"input": 0.10, "output": 0.40},
    "gemini-2.5-pro": {"input": 1.25, "output": 10.00},
    "gemini-2.0-flash": {"input": 0.10, "output": 0.40},
}


class Settings(BaseModel):
    """Runtime settings loaded from environment variables and optional Secret Manager."""

    # LLM Models (Single Source of Truth)
    adk_model: str = "gemini-3.5-flash-lite"
    eval_judge_model: str = "gemini-3.5-flash-lite"
    adk_max_tokens: int = 8192

    # Credentials & GCP
    google_api_key: str = ""
    google_cloud_project: str = ""
    use_secret_manager: bool = False
    tavily_api_key: str = ""

    # Pipeline Defaults
    crm_csv_path: str = "data/mock_crm.csv"
    default_sdr_id: str = "sdr_001"
    default_top_n: int = 5
    briefing_output_path: str = "data/briefing_sdr001.html"
    briefing_recipient_email: str = "sdr@example.com"

    # MCP & Integration Modes
    search_mode: Literal["auto", "live", "mock"] = "auto"
    integration_mode: Literal["auto", "live", "mock"] = "auto"
    allow_interactive_oauth: bool = False
    search_timeout_seconds: float = 5.0

    # Security
    enable_pii_masking: bool = True
    enable_input_sanitization: bool = True

    # Pricing table for Eval telemetry (USD per 1M tokens)
    model_pricing_usd_per_1m: dict[str, dict[str, float]] = Field(
        default_factory=lambda: {
            k: dict(v) for k, v in DEFAULT_MODEL_PRICING_USD_PER_1M.items()
        }
    )

    def estimate_cost_usd(
        self, model_name: str, prompt_tokens: int, candidates_tokens: int
    ) -> float:
        """Estimate LLM call cost in USD based on configured per-1M-token rates."""
        normalized = model_name.replace("models/", "").strip().lower()
        rates = self.model_pricing_usd_per_1m.get(
            normalized,
            self.model_pricing_usd_per_1m.get(
                "gemini-3.5-flash-lite", {"input": 0.30, "output": 2.50}
            ),
        )
        cost = (prompt_tokens / 1_000_000.0) * rates["input"] + (
            candidates_tokens / 1_000_000.0
        ) * rates["output"]
        return round(cost, 6)


def build_adk_gemini_model(model_name: str | None = None):
    """
    Create an ADK Gemini model wrapper configured with exponential retry on transient 429/503 errors.
    """
    from google.adk.models.google_llm import Gemini
    from google.genai import types

    resolved = (model_name or get_settings().adk_model).strip()
    return Gemini(
        model=resolved,
        retry_options=types.HttpRetryOptions(
            attempts=6,
            initial_delay=1.5,
            max_delay=20.0,
            exp_base=2.0,
            http_status_codes=[429, 500, 502, 503, 504],
        ),
    )


def get_settings(load_env: bool = True) -> Settings:
    """
    Build a fresh Settings object from environment variables (and Secret Manager when enabled).
    """
    if load_env:
        load_dotenv(PROJECT_ROOT / ".env", override=False)

    use_sm = _parse_bool(os.getenv("USE_SECRET_MANAGER"), False)
    gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
    google_api_key = gemini_api_key or os.getenv("GOOGLE_API_KEY", "").strip()
    if gemini_api_key:
        os.environ["GOOGLE_API_KEY"] = gemini_api_key
    elif not google_api_key and use_sm:
        google_api_key = get_secret("google-api-key").strip()
        if google_api_key:
            os.environ["GOOGLE_API_KEY"] = google_api_key

    tavily_api_key = os.getenv("TAVILY_API_KEY", "").strip()
    if not tavily_api_key and use_sm:
        tavily_api_key = get_secret("tavily-api-key").strip()

    raw_search_mode = os.getenv("SEARCH_MODE", "auto").strip().lower()
    search_mode: Literal["auto", "live", "mock"] = (
        raw_search_mode if raw_search_mode in {"auto", "live", "mock"} else "auto"  # type: ignore[assignment]
    )

    raw_integration_mode = os.getenv("INTEGRATION_MODE", "auto").strip().lower()
    integration_mode: Literal["auto", "live", "mock"] = (
        raw_integration_mode
        if raw_integration_mode in {"auto", "live", "mock"}
        else "auto"  # type: ignore[assignment]
    )

    adk_model = (
        os.getenv("ADK_MODEL", "gemini-3.5-flash-lite").strip()
        or "gemini-3.5-flash-lite"
    )
    eval_judge_model = (
        os.getenv("EVAL_JUDGE_MODEL", adk_model).strip() or adk_model
    )

    return Settings(
        adk_model=adk_model,
        eval_judge_model=eval_judge_model,
        adk_max_tokens=_parse_int(os.getenv("ADK_MAX_TOKENS"), 8192),
        google_api_key=google_api_key,
        google_cloud_project=os.getenv("GOOGLE_CLOUD_PROJECT", "").strip(),
        use_secret_manager=use_sm,
        tavily_api_key=tavily_api_key,
        crm_csv_path=os.getenv("CRM_CSV_PATH", "data/mock_crm.csv").strip()
        or "data/mock_crm.csv",
        default_sdr_id=os.getenv("DEFAULT_SDR_ID", "sdr_001").strip() or "sdr_001",
        default_top_n=_parse_int(os.getenv("DEFAULT_TOP_N"), 5),
        briefing_output_path=os.getenv(
            "BRIEFING_OUTPUT_PATH", "data/briefing_sdr001.html"
        ).strip()
        or "data/briefing_sdr001.html",
        briefing_recipient_email=os.getenv(
            "BRIEFING_RECIPIENT_EMAIL", "sdr@example.com"
        ).strip()
        or "sdr@example.com",
        search_mode=search_mode,
        integration_mode=integration_mode,
        allow_interactive_oauth=_parse_bool(
            os.getenv("ALLOW_INTERACTIVE_OAUTH"), False
        ),
        search_timeout_seconds=_parse_float(
            os.getenv("SEARCH_TIMEOUT_SECONDS"), 5.0
        ),
        enable_pii_masking=_parse_bool(os.getenv("ENABLE_PII_MASKING"), True),
        enable_input_sanitization=_parse_bool(
            os.getenv("ENABLE_INPUT_SANITIZATION"), True
        ),
    )


settings = get_settings()
