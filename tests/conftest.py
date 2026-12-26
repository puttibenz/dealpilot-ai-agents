"""
Shared pytest fixtures and test isolation harness for DealPilot.

Resets all module-level caches, restores `os.environ` snapshots cleanly, directs
database and mock persistence paths to per-test `tmp_path` directories, and provides
reusable fixtures (`temp_db_url`, `db_session`, `sample_leads_csv`, `auth_client`).
"""

from __future__ import annotations

import csv
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import config
import db.session as db_session_mod
import eval.judge as eval_judge_mod
import prompts.loader as prompts_loader
import security.secret_manager as secret_manager_mod
import tools.calendar_tools as calendar_tools_mod
import tools.email_tools as email_tools_mod
import tools.search_tools as search_tools_mod
import utils.logging as logging_mod
from db.session import init_db, session_scope
from services.artifact_store import LocalArtifactStore
from ui.app import CSRF_COOKIE_NAME, CSRF_HEADER_NAME, create_app

_ISOLATED_ENV_KEYS: tuple[str, ...] = (
    "APP_ENV",
    "LOG_LEVEL",
    "LOG_JSON",
    "ADK_MODEL",
    "RESEARCH_MODEL",
    "WRITER_MODEL",
    "EVAL_JUDGE_MODEL",
    "ADK_MAX_TOKENS",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "TAVILY_API_KEY",
    "HUBSPOT_ACCESS_TOKEN",
    "DATABASE_URL",
    "TOKEN_ENCRYPTION_KEY",
    "SESSION_SECRET_KEY",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "USE_SECRET_MANAGER",
    "CRM_BACKEND",
    "ARTIFACT_BACKEND",
    "GCS_BUCKET_NAME",
    "QUEUE_BACKEND",
    "CLOUD_TASKS_QUEUE_PATH",
    "CLOUD_TASKS_TARGET_URL",
    "CLOUD_TASKS_SERVICE_ACCOUNT",
    "IAP_AUDIENCE",
    "CRM_CSV_PATH",
    "DEFAULT_SDR_ID",
    "DEFAULT_TOP_N",
    "BRIEFING_OUTPUT_PATH",
    "BRIEFING_RECIPIENT_EMAIL",
    "ALLOWED_BRIEFING_DOMAINS",
    "EMERGENCY_KILL_SWITCH",
    "AUTO_SEND_BRIEFING",
    "GMAIL_CREDENTIALS_PATH",
    "CALENDAR_ID",
    "SEARCH_MODE",
    "INTEGRATION_MODE",
    "ALLOW_INTERACTIVE_OAUTH",
    "SEARCH_TIMEOUT_SECONDS",
    "RESEARCH_CACHE_TTL_SECONDS",
    "PIPELINE_TIMEOUT_SECONDS",
    "MAX_LLM_CALLS",
    "MAX_RUN_COST_USD",
    "ENABLE_PII_MASKING",
    "ENABLE_INPUT_SANITIZATION",
    "INTERNAL_TASK_TOKEN",
    "K_SERVICE",
)


def _reset_all_caches() -> None:
    config.clear_settings_cache()
    secret_manager_mod.clear_secret_cache()
    search_tools_mod.clear_search_cache()
    search_tools_mod.close_search_http_client()
    prompts_loader.clear_prompt_cache()
    db_session_mod.reset_engine_cache()
    logging_mod.clear_log_context()
    eval_judge_mod.reset_judge_client_cache()


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """
    Guarantee complete per-test isolation:
    - Snapshots and restores `os.environ` cleanly
    - Resets all application caches before and after every test
    - Sets safe dev defaults (`APP_ENV=dev`, `DATABASE_URL=sqlite:///<tmp_path>/test.db`)
    - Redirects mock JSON/token writes in `calendar_tools` and `email_tools` into `tmp_path`
      so tests never pollute `data/`
    """
    original_env = dict(os.environ)
    _reset_all_caches()

    for key in _ISOLATED_ENV_KEYS:
        os.environ.pop(key, None)

    test_db_path = (tmp_path / "test.db").as_posix()
    os.environ["APP_ENV"] = "dev"
    os.environ["DATABASE_URL"] = f"sqlite:///{test_db_path}"

    monkeypatch.setattr(calendar_tools_mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(email_tools_mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        config,
        "_build_settings",
        lambda *, load_env: config.Settings(_env_file=None),  # type: ignore[call-arg]
    )

    try:
        yield
    finally:
        _reset_all_caches()
        os.environ.clear()
        os.environ.update(original_env)
        config.clear_settings_cache()


@pytest.fixture
def temp_db_url(tmp_path: Path) -> str:
    """Return an isolated SQLite database URL under `tmp_path`."""
    return f"sqlite:///{(tmp_path / 'dealpilot_test.db').as_posix()}"


@pytest.fixture
def db_session(temp_db_url: str) -> Iterator[Session]:
    """Yield an initialized SQLAlchemy session backed by an isolated temp SQLite DB."""
    init_db(temp_db_url)
    with session_scope(temp_db_url) as session:
        yield session


@pytest.fixture
def sample_leads_csv(tmp_path: Path) -> Path:
    """Create a deterministic temporary CRM CSV file with diverse valid and opted-out leads."""
    csv_path = tmp_path / "sample_leads.csv"
    rows = [
        {
            "id": "lead_001",
            "name": "Elena Rostova",
            "company": "Stripe",
            "email": "elena@stripe-test.example",
            "deal_value": "185000",
            "deal_stage": "negotiation",
            "last_contact_date": "2026-12-23",
            "do_not_contact": "false",
            "notes": "Enterprise billing rollout planned for Q1.",
        },
        {
            "id": "lead_002",
            "name": "Marcus Vance",
            "company": "Snowflake",
            "email": "marcus@snowflake-test.example",
            "deal_value": "140000",
            "deal_stage": "proposal",
            "last_contact_date": "2026-12-20",
            "do_not_contact": "false",
            "notes": "Interested in automated account prep.",
        },
        {
            "id": "lead_003",
            "name": "Priya Patel",
            "company": "Datadog",
            "email": "priya@datadog-test.example",
            "deal_value": "95000",
            "deal_stage": "qualified",
            "last_contact_date": "2026-12-18",
            "do_not_contact": "false",
            "notes": "Evaluating observability workflow integration.",
        },
        {
            "id": "lead_004",
            "name": "Blocked Prospect",
            "company": "Cloudflare",
            "email": "optout@cloudflare-test.example",
            "deal_value": "250000",
            "deal_stage": "negotiation",
            "last_contact_date": "2026-12-24",
            "do_not_contact": "true",
            "notes": "Opted out of all outreach.",
        },
    ]
    fieldnames = list(rows[0].keys())
    with open(csv_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return csv_path


@pytest.fixture
def auth_client(
    temp_db_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    """
    FastAPI `TestClient` wired to an isolated temp DB and artifact store,
    logged in as `sdr_001` (`somchai@example.com`) with a valid CSRF header pre-populated.
    """
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("DATABASE_URL", temp_db_url)
    monkeypatch.setenv("SEARCH_MODE", "mock")
    monkeypatch.setenv("INTEGRATION_MODE", "mock")
    config.clear_settings_cache()

    init_db(temp_db_url)
    app = create_app()
    app.state.database_url = temp_db_url
    app.state.artifact_store = LocalArtifactStore(tmp_path / "artifacts")

    with TestClient(app) as client:
        login_resp = client.post(
            "/login",
            data={"email": "somchai@example.com"},
            follow_redirects=False,
        )
        assert login_resp.status_code == 303
        csrf_token = client.cookies.get(CSRF_COOKIE_NAME, "")
        assert csrf_token
        client.headers[CSRF_HEADER_NAME] = csrf_token
        yield client
