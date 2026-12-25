"""
Centralized configuration for DealPilot AI Agents.
Single source of truth for runtime environment, LLM models, secrets, storage/queue backends,
budget controls, security guardrails, and pricing telemetry.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from security.secret_manager import SecretManagerError, get_secret
from utils.logging import log_warning

PROJECT_ROOT = Path(__file__).resolve().parent

DEFAULT_DATABASE_URL = "sqlite:///data/dealpilot.db"
DEFAULT_INSECURE_SESSION_SECRET_KEY = "dev-only-insecure-session-key-change-me"  # noqa: S105  # nosec B105

DEFAULT_MODEL_PRICING_USD_PER_1M: dict[str, dict[str, float]] = {
    "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50},
    "gemini-3.6-flash": {"input": 0.75, "output": 3.75},
    "gemini-4-hydrogen": {"input": 1.50, "output": 7.50},
    "gemini-2.5-flash": {"input": 0.15, "output": 0.60},
    "gemini-2.5-flash-lite": {"input": 0.10, "output": 0.40},
    "gemini-2.5-pro": {"input": 1.25, "output": 10.00},
    "gemini-2.0-flash": {"input": 0.10, "output": 0.40},
}


class Settings(BaseSettings):
    """Typed runtime settings loaded from environment variables, .env, and optional Secret Manager."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Environment & Logging
    app_env: Literal["dev", "staging", "prod"] = "dev"
    log_level: str = "INFO"
    log_json: bool = False

    # LLM Models & Token Limits
    adk_model: str = "gemini-3.5-flash-lite"
    research_model: str | None = None
    writer_model: str | None = None
    eval_judge_model: str = "gemini-3.6-flash"
    adk_max_tokens: int = Field(default=4096, ge=256, le=65536)

    # Secrets (masked via SecretStr)
    google_api_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    gemini_api_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    tavily_api_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    hubspot_access_token: SecretStr = Field(default_factory=lambda: SecretStr(""))
    database_url: SecretStr = Field(default_factory=lambda: SecretStr(DEFAULT_DATABASE_URL))
    token_encryption_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    session_secret_key: SecretStr = Field(
        default_factory=lambda: SecretStr(DEFAULT_INSECURE_SESSION_SECRET_KEY)
    )

    # Cloud & Infrastructure
    google_cloud_project: str = ""
    google_cloud_location: str = "us-central1"
    google_genai_use_vertexai: bool = False
    use_secret_manager: bool = False
    crm_backend: Literal["postgres", "csv", "hubspot"] = "postgres"
    artifact_backend: Literal["local", "gcs"] = "local"
    gcs_bucket_name: str = ""
    queue_backend: Literal["postgres", "cloud_tasks"] = "postgres"
    cloud_tasks_queue_path: str = ""
    cloud_tasks_target_url: str = ""
    cloud_tasks_service_account: str = ""
    iap_audience: str = ""

    # Pipeline & Delivery Defaults
    crm_csv_path: str = "data/mock_crm.csv"
    default_sdr_id: str = "sdr_001"
    default_top_n: int = Field(default=5, ge=1, le=50)
    briefing_output_path: str = "data/briefing_sdr001.html"
    briefing_recipient_email: str = "sdr@example.com"
    allowed_briefing_domains: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # Outbound Controls & External Integrations
    emergency_kill_switch: bool = False
    auto_send_briefing: bool = True
    gmail_credentials_path: str = "credentials/client_secret.json"
    calendar_id: str = "primary"
    search_mode: Literal["auto", "live", "mock"] = "auto"
    integration_mode: Literal["auto", "live", "mock"] = "auto"
    allow_interactive_oauth: bool = False
    search_timeout_seconds: float = Field(default=5.0, gt=0.0, le=60.0)
    research_cache_ttl_seconds: int = Field(default=21600, ge=0)
    pipeline_timeout_seconds: float = Field(default=120.0, gt=0.0)
    max_llm_calls: int = Field(default=12, ge=1, le=100)
    max_run_cost_usd: float = Field(default=0.25, gt=0.0)

    # Security Guardrails
    enable_pii_masking: bool = True
    enable_input_sanitization: bool = True

    # Pricing table for telemetry & budget enforcement (USD per 1M tokens)
    model_pricing_usd_per_1m: dict[str, dict[str, float]] = Field(
        default_factory=lambda: {k: dict(v) for k, v in DEFAULT_MODEL_PRICING_USD_PER_1M.items()}
    )

    @field_validator(
        "app_env",
        "crm_backend",
        "artifact_backend",
        "queue_backend",
        "search_mode",
        "integration_mode",
        mode="before",
    )
    @classmethod
    def _normalize_lowercase_enum(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: Any) -> str:
        if value is None:
            return "INFO"
        cleaned = str(value).strip().upper()
        return cleaned or "INFO"

    @field_validator("research_model", "writer_model", mode="before")
    @classmethod
    def _empty_str_to_none(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @field_validator(
        "google_api_key",
        "gemini_api_key",
        "tavily_api_key",
        "hubspot_access_token",
        "database_url",
        "token_encryption_key",
        "session_secret_key",
        mode="before",
    )
    @classmethod
    def _strip_secret_whitespace(cls, value: Any) -> Any:
        if isinstance(value, SecretStr):
            return SecretStr(value.get_secret_value().strip())
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("allowed_briefing_domains", mode="before")
    @classmethod
    def _parse_allowed_briefing_domains(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError(
                        "allowed_briefing_domains JSON value must be a list of domains."
                    )
                return [
                    str(item).strip().lower().lstrip("@") for item in parsed if str(item).strip()
                ]
            return [
                item.strip().lower().lstrip("@") for item in stripped.split(",") if item.strip()
            ]
        if isinstance(value, (list, tuple, set)):
            return [str(item).strip().lower().lstrip("@") for item in value if str(item).strip()]
        raise ValueError(
            "allowed_briefing_domains must be a comma-separated string or list of strings."
        )

    @property
    def google_api_key_value(self) -> str:
        return self.google_api_key.get_secret_value()

    @property
    def tavily_api_key_value(self) -> str:
        return self.tavily_api_key.get_secret_value()

    @property
    def hubspot_access_token_value(self) -> str:
        return self.hubspot_access_token.get_secret_value()

    @property
    def database_url_value(self) -> str:
        return self.database_url.get_secret_value()

    @property
    def token_encryption_key_value(self) -> str:
        return self.token_encryption_key.get_secret_value()

    @property
    def session_secret_key_value(self) -> str:
        return self.session_secret_key.get_secret_value()

    def _fetch_secret_manager_value(self, secret_id: str, *, required: bool) -> str:
        try:
            value = get_secret(
                secret_id,
                use_secret_manager=True,
                project_id=self.google_cloud_project or None,
            ).strip()
        except SecretManagerError:
            if required:
                raise
            log_warning(
                "Optional secret '%s' could not be loaded from Secret Manager.",
                secret_id,
            )
            return ""
        if required and not value:
            raise SecretManagerError(
                f"Required secret '{secret_id}' loaded from Secret Manager is empty."
            )
        return value

    def _load_missing_secrets_from_secret_manager(self) -> None:
        strict_env = self.app_env in {"staging", "prod"}

        if not self.google_api_key_value and not self.google_genai_use_vertexai:
            val = self._fetch_secret_manager_value("google-api-key", required=True)
            self.google_api_key = SecretStr(val)

        if not self.tavily_api_key_value and self.search_mode != "mock":
            val = self._fetch_secret_manager_value("tavily-api-key", required=False)
            if val:
                self.tavily_api_key = SecretStr(val)

        if not self.hubspot_access_token_value and self.crm_backend == "hubspot":
            val = self._fetch_secret_manager_value("hubspot-access-token", required=True)
            self.hubspot_access_token = SecretStr(val)

        db_needs_secret = not self.database_url_value or (
            strict_env and self.database_url_value == DEFAULT_DATABASE_URL
        )
        if db_needs_secret:
            val = self._fetch_secret_manager_value(
                "database-url", required=strict_env or not self.database_url_value
            )
            if val:
                self.database_url = SecretStr(val)

        if not self.token_encryption_key_value:
            val = self._fetch_secret_manager_value("token-encryption-key", required=strict_env)
            if val:
                self.token_encryption_key = SecretStr(val)

        session_needs_secret = self.session_secret_key_value in {
            "",
            DEFAULT_INSECURE_SESSION_SECRET_KEY,
        }
        if session_needs_secret:
            val = self._fetch_secret_manager_value("session-secret-key", required=strict_env)
            if val:
                self.session_secret_key = SecretStr(val)

    @model_validator(mode="after")
    def _finalize_and_validate_runtime(self) -> Settings:
        # Fallback GEMINI_API_KEY -> google_api_key without mutating os.environ
        if not self.google_api_key_value and self.gemini_api_key.get_secret_value():
            self.google_api_key = SecretStr(self.gemini_api_key.get_secret_value())

        # Enable structured JSON logging automatically in staging/prod when unset
        if self.app_env in {"staging", "prod"} and "log_json" not in self.model_fields_set:
            self.log_json = True

        # Load missing secrets from GCP Secret Manager (fail-closed for required secrets)
        if self.use_secret_manager:
            self._load_missing_secrets_from_secret_manager()

        # In dev mode, an empty SESSION_SECRET_KEY= in .env falls back to the local dev default
        # so `/login` does not fail with 500 when copying `.env.example` directly.
        if self.app_env == "dev" and not self.session_secret_key_value:
            self.session_secret_key = SecretStr(DEFAULT_INSECURE_SESSION_SECRET_KEY)

        # Fail-closed production guardrails
        if self.app_env == "prod":
            errors: list[str] = []
            if self.search_mode == "mock":
                errors.append("SEARCH_MODE='mock' is forbidden when APP_ENV='prod'.")
            if self.integration_mode == "mock":
                errors.append("INTEGRATION_MODE='mock' is forbidden when APP_ENV='prod'.")
            if self.enable_pii_masking is False:
                errors.append("ENABLE_PII_MASKING=false is forbidden when APP_ENV='prod'.")
            if self.allow_interactive_oauth is True:
                errors.append("ALLOW_INTERACTIVE_OAUTH=true is forbidden when APP_ENV='prod'.")
            if not self.allowed_briefing_domains:
                errors.append("ALLOWED_BRIEFING_DOMAINS must be non-empty when APP_ENV='prod'.")
            if (
                not self.session_secret_key_value
                or self.session_secret_key_value == DEFAULT_INSECURE_SESSION_SECRET_KEY
            ):
                errors.append(
                    "SESSION_SECRET_KEY must be set to a strong non-default secret when APP_ENV='prod'."
                )
            if errors:
                raise ValueError("Invalid production configuration: " + " ".join(errors))

        return self

    def estimate_cost_usd(
        self, model_name: str, prompt_tokens: int, candidates_tokens: int
    ) -> float:
        """Estimate LLM call cost in USD based on configured per-1M-token rates."""
        normalized = model_name.replace("models/", "").strip().lower()
        rates = self.model_pricing_usd_per_1m.get(normalized)
        if rates is None:
            fallback_model = "gemini-3.5-flash-lite"
            log_warning(
                "Unknown model '%s' in pricing table; falling back to '%s' rates.",
                normalized,
                fallback_model,
            )
            rates = self.model_pricing_usd_per_1m.get(
                fallback_model, {"input": 0.30, "output": 2.50}
            )
        cost = (prompt_tokens / 1_000_000.0) * rates["input"] + (
            candidates_tokens / 1_000_000.0
        ) * rates["output"]
        return round(cost, 6)


def _build_settings(*, load_env: bool) -> Settings:
    env_file = (PROJECT_ROOT / ".env") if load_env else None
    return Settings(_env_file=env_file)  # type: ignore[call-arg]


@lru_cache(maxsize=1)
def _get_cached_settings() -> Settings:
    return _build_settings(load_env=True)


def clear_settings_cache() -> None:
    """Clear the cached Settings instance."""
    _get_cached_settings.cache_clear()


def get_settings(load_env: bool = True, *, use_cache: bool = True) -> Settings:
    """
    Load runtime Settings from environment variables (and `.env` when `load_env=True`).
    Never mutates `os.environ`.
    """
    if use_cache and load_env:
        return _get_cached_settings()
    return _build_settings(load_env=load_env)


@lru_cache(maxsize=1)
def _get_configured_gemini_class() -> type[Any]:
    from google.adk.models.google_llm import Gemini
    from google.genai import types

    class ConfiguredGemini(Gemini):
        """ADK Gemini subclass applying default GenerateContentConfig limits cleanly."""

        default_generate_content_config: types.GenerateContentConfig | None = Field(
            default=None, exclude=True
        )

        async def generate_content_async(self, llm_request: Any, stream: bool = False) -> Any:
            if self.default_generate_content_config is not None:
                if llm_request.config is None:
                    llm_request.config = self.default_generate_content_config.model_copy(deep=True)
                else:
                    if (
                        getattr(llm_request.config, "max_output_tokens", None) is None
                        and self.default_generate_content_config.max_output_tokens is not None
                    ):
                        llm_request.config.max_output_tokens = (
                            self.default_generate_content_config.max_output_tokens
                        )
                    if (
                        getattr(llm_request.config, "temperature", None) is None
                        and self.default_generate_content_config.temperature is not None
                    ):
                        llm_request.config.temperature = (
                            self.default_generate_content_config.temperature
                        )
            async for response in super().generate_content_async(llm_request, stream=stream):
                yield response

    return ConfiguredGemini


def build_adk_gemini_model(
    model_name: str | None = None,
    *,
    temperature: float | None = None,
    max_output_tokens: int | None = None,
) -> Any:
    """
    Create an ADK Gemini model wrapper configured with exponential retry on transient
    429/5xx errors, explicit token/temperature config, and explicit API/Vertex client_kwargs.
    """
    from google.genai import types

    settings = get_settings()
    resolved = (model_name or settings.adk_model).strip()
    resolved_max_tokens = (
        max_output_tokens if max_output_tokens is not None else settings.adk_max_tokens
    )
    retry_options = types.HttpRetryOptions(
        attempts=6,
        initial_delay=1.5,
        max_delay=20.0,
        exp_base=2.0,
        http_status_codes=[429, 500, 502, 503, 504],
    )

    gen_config_kwargs: dict[str, Any] = {"max_output_tokens": resolved_max_tokens}
    if temperature is not None:
        gen_config_kwargs["temperature"] = temperature
    default_gen_config = types.GenerateContentConfig(**gen_config_kwargs)

    client_kwargs: dict[str, Any] | None = None
    if settings.google_genai_use_vertexai:
        client_kwargs = {"vertexai": True}
        if settings.google_cloud_project:
            client_kwargs["project"] = settings.google_cloud_project
        if settings.google_cloud_location:
            client_kwargs["location"] = settings.google_cloud_location
    elif settings.google_api_key_value:
        client_kwargs = {"api_key": settings.google_api_key_value}

    ConfiguredGemini = _get_configured_gemini_class()
    return ConfiguredGemini(
        model=resolved,
        retry_options=retry_options,
        client_kwargs=client_kwargs,
        default_generate_content_config=default_gen_config,
    )


__all__ = [
    "PROJECT_ROOT",
    "DEFAULT_DATABASE_URL",
    "DEFAULT_INSECURE_SESSION_SECRET_KEY",
    "DEFAULT_MODEL_PRICING_USD_PER_1M",
    "Settings",
    "get_settings",
    "clear_settings_cache",
    "build_adk_gemini_model",
]
