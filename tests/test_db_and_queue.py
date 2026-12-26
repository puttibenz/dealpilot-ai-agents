"""
Tests for Database Models, Alembic Migrations, Repositories (Postgres & HubSpot),
Research Cache, Encrypted OAuth Token Store, Artifact Stores (Local & GCS),
Job Queues (Postgres & Cloud Tasks), and Standalone Worker (`worker.py`).
"""

from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from cryptography.fernet import Fernet
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.orm import Session

import worker as worker_mod
from config import PROJECT_ROOT, Settings
from db.models import (
    AuditEvent,
    CompanyResearchCache,
    LeadRecord,
    OAuthTokenRecord,
    PipelineRun,
    RunLog,
    SDRUser,
    SuppressionEntry,
    utcnow,
)
from db.session import (
    append_run_log,
    get_engine,
    init_db,
    normalize_database_url,
    reset_engine_cache,
    session_scope,
)
from models.schemas import CompanyResearch, IntegrationError, Lead, PipelineRunStatus
from services.artifact_store import GCSArtifactStore, LocalArtifactStore, get_artifact_store
from services.crm_repository import (
    CSVCRMRepository,
    HubSpotCRMRepository,
    PostgresCRMRepository,
    get_crm_repository,
)
from services.job_queue import CloudTasksDispatcher, PostgresJobQueue, get_job_dispatcher
from services.oauth_store import (
    OAuthTokenStore,
    build_google_auth_url,
    exchange_code_for_token,
)
from services.research_cache import get_cached_research, set_cached_research


def test_db_init_seeding_idempotency_url_normalization_and_redacted_logs(
    temp_db_url: str,
) -> None:
    """Verify init_db seeds SDR users once, normalize_database_url upgrades postgres://, and append_run_log redacts."""
    assert (
        normalize_database_url("postgres://u:p@host:5432/db")
        == "postgresql+psycopg://u:p@host:5432/db"
    )
    assert (
        normalize_database_url("postgresql://u:p@host:5432/db")
        == "postgresql+psycopg://u:p@host:5432/db"
    )

    init_db(temp_db_url)
    init_db(temp_db_url)  # idempotent second call

    with session_scope(temp_db_url) as session:
        users = list(session.scalars(select(SDRUser)).all())
        assert {u.sdr_id for u in users} == {"sdr_001", "sdr_002"}
        assert users[0].created_at.tzinfo is not None

        run = PipelineRun(run_id="run_log_test", sdr_id="sdr_001", status="running")
        session.add(run)
        session.flush()
        log_row = append_run_log(
            session, "run_log_test", "info", "Sent to secret@example.com phone 555-123-4567"
        )
        assert log_row.level == "INFO"
        assert "secret@example.com" not in log_row.message
        assert "[REDACTED_EMAIL]" in log_row.message
        assert "[REDACTED_PHONE]" in log_row.message


def test_alembic_upgrade_head_and_downgrade_base_roundtrip(tmp_path: Path) -> None:
    """Verify Alembic migration 0001_initial cleanly upgrades to head, downgrades to base, and re-upgrades."""
    mig_db_url = f"sqlite:///{(tmp_path / 'alembic_roundtrip.db').as_posix()}"
    alembic_cfg = AlembicConfig(str(PROJECT_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(PROJECT_ROOT / "db" / "migrations"))
    alembic_cfg.set_main_option("sqlalchemy.url", mig_db_url)

    expected_tables = {
        "sdr_users",
        "leads",
        "suppression_list",
        "oauth_tokens",
        "company_research_cache",
        "pipeline_runs",
        "run_logs",
        "outbound_approvals",
        "idempotency_keys",
        "audit_events",
    }

    alembic_command.upgrade(alembic_cfg, "head")
    engine = get_engine(mig_db_url)
    tables_after_up = set(sa_inspect(engine).get_table_names())
    assert expected_tables.issubset(tables_after_up)

    alembic_command.downgrade(alembic_cfg, "base")
    reset_engine_cache()
    engine_down = get_engine(mig_db_url)
    tables_after_down = set(sa_inspect(engine_down).get_table_names())
    assert not (expected_tables & tables_after_down)

    alembic_command.upgrade(alembic_cfg, "head")
    reset_engine_cache()
    engine_reup = get_engine(mig_db_url)
    assert expected_tables.issubset(set(sa_inspect(engine_reup).get_table_names()))


def test_postgres_and_csv_crm_repositories(db_session: Session, sample_leads_csv: Path) -> None:
    """Verify PostgresCRMRepository import_csv_bytes, suppression filtering, upsert, and log_activity."""
    repo = PostgresCRMRepository(db_session)

    imported, warnings = repo.import_csv_bytes(sample_leads_csv.read_bytes())
    assert imported == 4
    assert warnings == []

    # Add suppression entry matching lead_002
    db_session.add(
        SuppressionEntry(email="marcus@snowflake-test.example", reason="opt_out", source="test")
    )
    db_session.flush()

    # fetch_leads excludes do_not_contact (lead_004) AND suppressed (lead_002)
    eligible = repo.fetch_leads(include_suppressed=False)
    assert {lead.id for lead in eligible} == {"lead_001", "lead_003"}

    all_leads = repo.fetch_leads(include_suppressed=True)
    assert len(all_leads) == 4

    # Upsert updates existing record cleanly
    updated_lead = Lead(
        id="lead_001",
        name="Elena Updated",
        company="Stripe",
        email="elena@stripe-test.example",
        deal_value=220000.0,
        deal_stage="negotiation",
        last_contact_date=date(2026, 12, 24),
    )
    assert repo.upsert_leads([updated_lead]) == 1
    assert db_session.get(LeadRecord, "lead_001").deal_value == 220000.0  # type: ignore[union-attr]

    # log_activity updates last_contact_date and creates AuditEvent
    assert (
        repo.log_activity("lead_001", "prospect_email", "Sent to elena@stripe-test.example") is True
    )
    assert repo.log_activity("nonexistent_lead", "prospect_email", "Missing") is False
    audits = list(
        db_session.scalars(
            select(AuditEvent).where(AuditEvent.action == "crm_activity:prospect_email")
        ).all()
    )
    assert len(audits) == 1
    assert "elena@stripe-test.example" not in audits[0].metadata_json

    # Missing CSV columns & invalid UTF-8 handling
    cnt, missing_warns = repo.import_csv_bytes(b"id,name\n1,OnlyTwoCols\n")
    assert cnt == 0
    assert "Missing required CSV columns" in missing_warns[0]
    with pytest.raises(ValueError, match="UTF-8"):
        repo.import_csv_bytes(b"\xff\xfe\x00")

    # CSVCRMRepository + factory
    csv_repo = CSVCRMRepository(sample_leads_csv, session=db_session)
    assert {lead.id for lead in csv_repo.fetch_leads()} == {"lead_001", "lead_003"}
    assert csv_repo.log_activity("lead_001", "note", "Logged") is True
    with pytest.raises(NotImplementedError):
        csv_repo.upsert_leads([])

    pg_settings = Settings(_env_file=None, crm_backend="postgres")  # type: ignore[call-arg]
    csv_settings = Settings(_env_file=None, crm_backend="csv")  # type: ignore[call-arg]
    assert isinstance(get_crm_repository(pg_settings, session=db_session), PostgresCRMRepository)
    assert isinstance(get_crm_repository(csv_settings, session=db_session), CSVCRMRepository)
    with pytest.raises(IntegrationError, match="HUBSPOT_ACCESS_TOKEN"):
        get_crm_repository(Settings(_env_file=None, crm_backend="hubspot"))  # type: ignore[call-arg]


def test_hubspot_crm_repository_pagination_429_retry_and_notes_writeback() -> None:
    """Verify HubSpotCRMRepository handles pagination, 429 retry, stage/opt-out filtering, and notes."""
    call_counter = {"deals_page1": 0, "notes": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer pat-test-token"
        path = request.url.path
        if path == "/crm/v3/objects/deals":
            after = request.url.params.get("after")
            if after is None:
                call_counter["deals_page1"] += 1
                if call_counter["deals_page1"] == 1:
                    return httpx.Response(429, json={"message": "rate limited"})
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "id": "101",
                                "properties": {
                                    "dealname": "Stripe Expansion",
                                    "amount": "160000",
                                    "dealstage": "contractsent",
                                    "hs_lastmodifieddate": "2026-12-23T10:00:00Z",
                                },
                                "associations": {"contacts": {"results": [{"id": "c1"}]}},
                            },
                            {
                                "id": "102",
                                "properties": {
                                    "dealname": "Closed Deal",
                                    "amount": "90000",
                                    "dealstage": "closedwon",
                                },
                                "associations": {"contacts": {"results": [{"id": "c1"}]}},
                            },
                        ],
                        "paging": {"next": {"after": "cursor_2"}},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "103",
                            "properties": {
                                "dealname": "Snowflake Renewal",
                                "amount": "110000",
                                "dealstage": "presentationscheduled",
                                "closedate": "2026-12-22",
                            },
                            "associations": {"contacts": {"results": [{"id": "c2"}]}},
                        },
                        {
                            "id": "104",
                            "properties": {
                                "dealname": "Opted Out Deal",
                                "amount": "200000",
                                "dealstage": "negotiation",
                            },
                            "associations": {"contacts": {"results": [{"id": "c3"}]}},
                        },
                    ]
                },
            )
        if path == "/crm/v3/objects/contacts/c1":
            return httpx.Response(
                200,
                json={
                    "properties": {
                        "firstname": "Alice",
                        "lastname": "Johnson",
                        "email": "alice@stripe.example",
                        "company": "Stripe",
                        "hs_email_optout": "false",
                    }
                },
            )
        if path == "/crm/v3/objects/contacts/c2":
            return httpx.Response(
                200,
                json={
                    "properties": {
                        "firstname": "Bob",
                        "lastname": "Lee",
                        "email": "bob@snowflake.example",
                        "company": "Snowflake",
                        "hs_email_optout": "false",
                    }
                },
            )
        if path == "/crm/v3/objects/contacts/c3":
            return httpx.Response(
                200,
                json={
                    "properties": {
                        "firstname": "No",
                        "lastname": "Contact",
                        "email": "optout@blocked.example",
                        "company": "Blocked",
                        "hs_email_optout": "true",
                    }
                },
            )
        if path == "/crm/v3/objects/notes" and request.method == "POST":
            call_counter["notes"] += 1
            body = json.loads(request.content.decode("utf-8"))
            assert "hs_note_body" in body["properties"]
            return httpx.Response(201, json={"id": "note_999"})
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    with httpx.Client(transport=transport) as client:
        hs_repo = HubSpotCRMRepository("pat-test-token", client=client)
        leads = hs_repo.fetch_leads()
        assert call_counter["deals_page1"] == 2  # proved 429 retry worked!
        assert len(leads) == 2
        assert [lead.id for lead in leads] == ["hs_deal_101", "hs_deal_103"]
        assert leads[0].deal_stage == "negotiation"
        assert leads[1].deal_stage == "proposal"
        assert hs_repo.log_activity("hs_deal_101", "prospect_email", "Sent email") is True
        assert call_counter["notes"] == 1

    # Fatal 401 raises IntegrationError
    err_transport = httpx.MockTransport(
        lambda _req: httpx.Response(401, json={"message": "unauthorized"})
    )
    with httpx.Client(transport=err_transport) as bad_client:
        bad_repo = HubSpotCRMRepository("bad-token", client=bad_client)
        with pytest.raises(IntegrationError, match="HubSpot API"):
            bad_repo.fetch_leads()


def test_research_cache_ttl_hit_expiry_and_corruption(db_session: Session) -> None:
    """Verify research_cache TTL hit returns search_mode='cache' and expired/corrupt entries miss."""
    dossier = CompanyResearch(
        company="Stripe",
        recent_news=["Stripe launches enterprise AI billing."],
        pain_points=["Manual reconciliation overhead."],
        talking_points=["Congrats on Stripe's billing launch!"],
        sources=["https://stripe.com/newsroom"],
        search_mode="tavily",
    )

    assert get_cached_research("Stripe", session=db_session) is None
    set_cached_research(dossier, ttl_seconds=0, session=db_session)
    assert get_cached_research("Stripe", session=db_session) is None

    set_cached_research(dossier, ttl_seconds=3600, session=db_session)
    hit = get_cached_research("  STRIPE ", session=db_session)
    assert hit is not None
    assert hit.company == "Stripe"
    assert hit.search_mode == "cache"

    # Expire entry -> returns None
    row = db_session.get(CompanyResearchCache, "stripe")
    assert row is not None
    row.expires_at = utcnow() - timedelta(seconds=10)
    db_session.flush()
    assert get_cached_research("Stripe", session=db_session) is None

    # Corrupt JSON entry with future expiry -> safely returns None
    row.expires_at = utcnow() + timedelta(seconds=600)
    row.payload_json = "{corrupt"
    db_session.flush()
    assert get_cached_research("Stripe", session=db_session) is None


def test_oauth_token_store_encryption_prod_fail_closed_and_refresh_saver(
    db_session: Session,
    tmp_path: Path,
) -> None:
    """Verify OAuthTokenStore Fernet encryption at rest, prod missing-key fail-closed, and refresh adapter."""
    # Prod/staging without TOKEN_ENCRYPTION_KEY fails closed
    with pytest.raises(ValueError, match="TOKEN_ENCRYPTION_KEY is required"):
        OAuthTokenStore(db_session, encryption_key="", app_env="prod")
    with pytest.raises(ValueError, match="TOKEN_ENCRYPTION_KEY is required"):
        OAuthTokenStore(db_session, encryption_key="", app_env="staging")
    with pytest.raises(ValueError, match="Invalid TOKEN_ENCRYPTION_KEY"):
        OAuthTokenStore(db_session, encryption_key="not-a-valid-fernet-key", app_env="dev")

    key = Fernet.generate_key().decode("ascii")
    store = OAuthTokenStore(db_session, encryption_key=key, app_env="prod")

    token_payload = {
        "token": "ya29.super-secret-access-token",
        "refresh_token": "1//refresh-token-xyz",
        "expiry": "2026-12-31T23:59:59Z",
    }
    rec = store.save_token(
        "sdr_001",
        "google_calendar",
        token_payload,
        ["https://www.googleapis.com/auth/calendar.events"],
    )
    assert rec.encrypted_token_blob != json.dumps(token_payload)
    assert "ya29.super-secret-access-token" not in rec.encrypted_token_blob
    assert rec.expires_at is not None

    loaded = store.load_token("sdr_001", "google_calendar")
    assert loaded == token_payload

    # Wrong Fernet key fails decryption cleanly
    other_store = OAuthTokenStore(
        db_session, encryption_key=Fernet.generate_key().decode("ascii"), app_env="prod"
    )
    with pytest.raises(ValueError, match="Unable to decrypt"):
        other_store.load_token("sdr_001", "google_calendar")

    # Refresh saver adapter persists refreshed token transparently
    saver = store.build_refresh_saver("sdr_001", "google_calendar")
    assert saver.load() == token_payload
    refreshed = {**token_payload, "token": "ya29.refreshed-token"}
    saver(json.dumps(refreshed))
    assert store.load_token("sdr_001", "google_calendar") == refreshed

    # Delete token & unsupported provider check
    assert store.delete_token("sdr_001", "google_calendar") is True
    assert store.delete_token("sdr_001", "google_calendar") is False
    assert db_session.scalar(select(OAuthTokenRecord)) is None
    with pytest.raises(ValueError, match="Unsupported OAuth provider"):
        store.load_token("sdr_001", "invalid_provider")

    # Mocked Google Web OAuth helpers (PKCE + least-privilege split scopes)
    from services.oauth_store import generate_pkce_code_verifier, load_google_client_config

    verifier = generate_pkce_code_verifier()
    assert 43 <= len(verifier) <= 128

    fake_flow = MagicMock()
    fake_flow.authorization_url.return_value = (
        "https://accounts.google.com/o/oauth2/auth?state=s1",
        "s1",
    )
    fake_flow.credentials.to_json.return_value = json.dumps({"token": "exchanged_tok"})
    with patch(
        "google_auth_oauthlib.flow.Flow.from_client_config", return_value=fake_flow
    ) as mock_from_cfg:
        auth_url = build_google_auth_url(
            {"web": {}}, ["scope1"], "https://app/cb", "s1", code_verifier=verifier
        )
        assert auth_url.startswith("https://accounts.google.com/")
        exchanged = exchange_code_for_token(
            {"web": {}}, ["scope1"], "https://app/cb", "code123", code_verifier=verifier
        )
        assert exchanged["token"] == "exchanged_tok"
        for call in mock_from_cfg.call_args_list:
            assert call.kwargs["autogenerate_code_verifier"] is False
            assert call.kwargs["code_verifier"] == verifier
        assert fake_flow.authorization_url.call_args.kwargs["include_granted_scopes"] == "false"

    # Connection status summary & client config loader
    status_before = store.get_connection_status("sdr_001")
    assert status_before["google_gmail"]["connected"] is False
    assert status_before["google_calendar"]["connected"] is False
    store.save_token("sdr_001", "google_gmail", {"token": "tok_g"}, scopes=["gmail.send"])
    status_after = store.get_connection_status("sdr_001")
    assert status_after["google_gmail"]["connected"] is True
    assert status_after["google_calendar"]["connected"] is False

    secret_file = tmp_path / "client_secret.json"
    secret_file.write_text(json.dumps({"web": {"client_id": "cid"}}), encoding="utf-8")
    loaded_cfg = load_google_client_config(secret_file)
    assert loaded_cfg["web"]["client_id"] == "cid"
    bad_file = tmp_path / "bad_secret.json"
    bad_file.write_text(json.dumps({"other": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="top-level 'web' or 'installed'"):
        load_google_client_config(bad_file)
    with pytest.raises(FileNotFoundError):
        load_google_client_config(tmp_path / "missing.json")


def test_local_and_gcs_artifact_stores(tmp_path: Path) -> None:
    """Verify LocalArtifactStore confinement and mocked GCSArtifactStore operations."""
    local = LocalArtifactStore(tmp_path / "briefings")
    uri = local.save_html("day1.html", "<h1>Briefing</h1>")
    assert local.exists(uri) is True
    assert local.read_html(uri) == "<h1>Briefing</h1>"
    assert local.exists("../escape.html") is False
    with pytest.raises(ValueError, match="escapes allowed directory"):
        local.save_html("../escape.html", "<h1>No</h1>")
    with pytest.raises(ValueError, match="Disallowed file suffix"):
        local.save_html("script.js", "alert(1)")

    # Mocked GCSArtifactStore
    blob_data: dict[str, bytes] = {}

    class _FakeBlob:
        def __init__(self, name: str) -> None:
            self.name = name

        def upload_from_string(self, data: bytes, content_type: str = "") -> None:
            blob_data[self.name] = data

        def download_as_text(self, encoding: str = "utf-8") -> str:
            return blob_data[self.name].decode(encoding)

        def exists(self) -> bool:
            return self.name in blob_data

    class _FakeBucket:
        def blob(self, name: str) -> _FakeBlob:
            return _FakeBlob(name)

    fake_gcs_client = MagicMock()
    fake_gcs_client.bucket.return_value = _FakeBucket()

    gcs = GCSArtifactStore("dealpilot-artifacts", client=fake_gcs_client)
    gs_uri = gcs.save_html("sdr_001_run1.html", "<h1>GCS Briefing</h1>")
    assert gs_uri == "gs://dealpilot-artifacts/briefings/sdr_001_run1.html"
    assert gcs.exists(gs_uri) is True
    assert gcs.read_html(gs_uri) == "<h1>GCS Briefing</h1>"
    assert gcs.exists("gs://wrong-bucket/briefings/a.html") is False
    with pytest.raises(ValueError, match="Unsafe GCS artifact path"):
        gcs.save_html("../evil.html", "<h1>Bad</h1>")
    with pytest.raises(ValueError, match="Disallowed artifact suffix"):
        gcs.save_html("bad.txt", "nope")

    local_settings = Settings(_env_file=None, artifact_backend="local")  # type: ignore[call-arg]
    assert isinstance(get_artifact_store(local_settings), LocalArtifactStore)
    assert isinstance(
        get_artifact_store(
            Settings(_env_file=None, artifact_backend="gcs", gcs_bucket_name="bkt")  # type: ignore[call-arg]
        ),
        GCSArtifactStore,
    )


def test_job_queues_and_worker_process_one_job_and_loop(
    temp_db_url: str,
) -> None:
    """Verify PostgresJobQueue, CloudTasksDispatcher (mocked), and worker.process_one_job + run_worker_loop."""
    init_db(temp_db_url)
    queue = PostgresJobQueue()

    with session_scope(temp_db_url) as session:
        # Empty queue returns None
        assert queue.claim_next_job(session) is None

        run1 = queue.enqueue(
            session,
            sdr_id="sdr_001",
            params={"top_n": 2},
            actor="somchai@example.com",
            trace_id="t1",
        )
        run2 = queue.enqueue(
            session, sdr_id="sdr_002", params={"top_n": 1}, actor="kevin@example.com", trace_id="t2"
        )
        run1_id, run2_id = run1.run_id, run2.run_id

        # Claim FIFO
        claimed = queue.claim_next_job(session)
        assert claimed is not None
        assert claimed.run_id == run1_id
        assert claimed.status == PipelineRunStatus.RUNNING.value

        # Cancel run2 while queued
        cancelled = queue.cancel_job(session, run2_id, actor="kevin@example.com")
        assert cancelled.status == PipelineRunStatus.CANCELLED.value

    # CloudTasksDispatcher mocked client
    fake_tasks_client = MagicMock()
    dispatcher = CloudTasksDispatcher(
        queue_path="projects/p/locations/us-central1/queues/dealpilot",
        target_url="https://dealpilot.example.com/internal/tasks/execute",
        service_account_email="tasks@p.iam.gserviceaccount.com",
        client=fake_tasks_client,
    )
    with session_scope(temp_db_url) as session:
        ct_run = dispatcher.enqueue(
            session, sdr_id="sdr_001", params={"top_n": 1}, actor="somchai@example.com"
        )
        assert ct_run.status == PipelineRunStatus.QUEUED.value
        assert fake_tasks_client.create_task.call_count == 1
        # Clean up queued row before worker tests
        queue.cancel_job(session, ct_run.run_id, actor="test")

    # CloudTasksDispatcher failure marks run failed & raises IntegrationError
    fake_tasks_client.create_task.side_effect = RuntimeError("Tasks RPC 503")
    with session_scope(temp_db_url) as session:
        with pytest.raises(IntegrationError, match="Failed to dispatch Cloud Task"):
            dispatcher.enqueue(session, sdr_id="sdr_001", params={}, actor="somchai@example.com")

    queue_settings = Settings(_env_file=None, queue_backend="postgres")  # type: ignore[call-arg]
    assert isinstance(get_job_dispatcher(queue_settings), PostgresJobQueue)

    # worker.process_one_job: empty -> False, success -> completed/pending_approval, failure -> failed
    assert worker_mod.process_one_job(database_url=temp_db_url) is False

    with session_scope(temp_db_url) as session:
        ok_run = queue.enqueue(
            session, sdr_id="sdr_001", params={"top_n": 1}, actor="somchai@example.com"
        )
        ok_run_id = ok_run.run_id

    with patch.object(
        worker_mod,
        "_execute_pipeline_job",
        return_value={
            "briefing_artifact_uri": "data/b.html",
            "metrics": {"total_tokens": 50},
            "prompt_hashes": {"writer": "abc"},
            "pending_approval_ids": ["ap1"],
        },
    ):
        assert worker_mod.process_one_job(database_url=temp_db_url) is True

    with session_scope(temp_db_url) as session:
        finished = session.get(PipelineRun, ok_run_id)
        assert finished is not None
        assert finished.status == PipelineRunStatus.PENDING_APPROVAL.value
        assert finished.briefing_artifact_uri == "data/b.html"
        assert finished.finished_at is not None

    # Failing job transitions to FAILED with PII-redacted error_message
    with session_scope(temp_db_url) as session:
        err_run = queue.enqueue(
            session, sdr_id="sdr_001", params={"top_n": 1}, actor="somchai@example.com"
        )
        err_run_id = err_run.run_id

    with patch.object(
        worker_mod,
        "_execute_pipeline_job",
        side_effect=RuntimeError("Worker crash for bob@secret.example"),
    ):
        assert worker_mod.process_one_job(database_url=temp_db_url) is True

    with session_scope(temp_db_url) as session:
        failed = session.get(PipelineRun, err_run_id)
        assert failed is not None
        assert failed.status == PipelineRunStatus.FAILED.value
        assert failed.error_message is not None
        assert "bob@secret.example" not in failed.error_message
        assert "[REDACTED_EMAIL]" in failed.error_message
        logs = list(session.scalars(select(RunLog).where(RunLog.run_id == err_run_id)).all())
        assert any(row.level == "ERROR" for row in logs)

    # worker.run_worker_loop with max_iterations=1 & invalid poll_interval
    worker_mod.run_worker_loop(poll_interval=0.01, database_url=temp_db_url, max_iterations=1)
    with pytest.raises(ValueError, match="poll_interval must be > 0"):
        worker_mod.run_worker_loop(poll_interval=0.0, database_url=temp_db_url)

    # worker._execute_pipeline_job supports both sync and async callables
    async def _async_job(
        run_id: str, params: dict[str, object], *, db_session: object
    ) -> dict[str, str]:
        return {"run_id": run_id, "mode": "async"}

    fake_main = MagicMock(run_pipeline_job=_async_job)
    with patch("worker.importlib.import_module", return_value=fake_main):
        res_async = worker_mod._execute_pipeline_job("r_async", {}, db_session=None)
    assert res_async["mode"] == "async"

    # worker.main --once executes cleanly
    with patch.object(sys, "argv", ["dealpilot-worker", "--once", "--database-url", temp_db_url]):
        worker_mod.main()
