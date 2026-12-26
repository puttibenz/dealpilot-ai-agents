"""
Comprehensive FastAPI Portal & Security Auth Tests (`ui/app.py` and `security/auth.py`):
- `/health` (proving zero `get_settings()` call), `/ready` (200 & 503), `/run/start` 404
- Unauthenticated 401, dev `/login` + HttpOnly/SameSite cookie, prod `/login` & `/logout` 404
- IAP JWT & OIDC Bearer verification (mocked `google.oauth2.id_token`)
- CSRF 403 rejection & cross-SDR RBAC 403
- Jobs lifecycle (`POST /api/v1/jobs`, `GET /api/v1/jobs/{id}`, cancel, SSE `?once=true`)
- Sandboxed `/runs/{id}/briefing` strict CSP, `/approvals` XSS escaping
- Approve (with edits, idempotency, suppression 403, kill-switch 403) & Reject
- CRM import (CSV & JSON), Suppression API, `/internal/tasks/execute` OIDC + dev auth
- 429 rate limiting, security headers verification, and `/logout`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import config
import ui.app as ui_app_mod
from config import Settings
from db.models import OutboundApproval, PipelineRun, SDRUser
from db.session import append_run_log, init_db, session_scope
from security.auth import (
    DEV_USER_EMAIL_HEADER,
    IAP_JWT_HEADER,
    INTERNAL_TASK_TOKEN_HEADER,
    SESSION_COOKIE_NAME,
    SlidingWindowRateLimiter,
    create_session_cookie,
    generate_csrf_token,
    parse_session_cookie,
    verify_csrf_token,
)
from services.artifact_store import LocalArtifactStore
from ui.app import (
    BRIEFING_IFRAME_CSP,
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    PORTAL_CSP,
    create_app,
)


def _build_test_app(
    temp_db_url: str,
    tmp_path: Path,
    *,
    settings: Settings | None = None,
) -> tuple[Any, LocalArtifactStore]:
    init_db(temp_db_url)
    app = create_app()
    app.state.database_url = temp_db_url
    store = LocalArtifactStore(tmp_path / "artifacts")
    app.state.artifact_store = store
    if settings is not None:
        app.state.settings = settings
    return app, store


def _prod_settings(temp_db_url: str, **overrides: Any) -> Settings:
    kwargs: dict[str, Any] = {
        "app_env": "prod",
        "database_url": temp_db_url,
        "search_mode": "live",
        "integration_mode": "live",
        "enable_pii_masking": True,
        "allow_interactive_oauth": False,
        "allowed_briefing_domains": ["example.com"],
        "session_secret_key": "strong-prod-session-secret-0123456789abcdef",
        "iap_audience": "/projects/12345/global/backendServices/999",
        "cloud_tasks_target_url": "https://dealpilot.example.com/internal/tasks/execute",
        "cloud_tasks_service_account": "tasks-invoker@proj.iam.gserviceaccount.com",
    }
    kwargs.update(overrides)
    return Settings(_env_file=None, **kwargs)  # type: ignore[call-arg]


def test_health_zero_settings_call_ready_and_legacy_route_removed(
    temp_db_url: str, tmp_path: Path
) -> None:
    """Verify /health never invokes get_settings(), /ready checks DB (200 & 503), and /run/start is 404."""
    app, _ = _build_test_app(temp_db_url, tmp_path)

    with TestClient(app) as client:
        # /health MUST succeed even if get_settings() blows up!
        with patch.object(
            ui_app_mod, "get_settings", side_effect=AssertionError("get_settings called on /health")
        ):
            r_health = client.get("/health")
            r_api_health = client.get("/api/health")

        assert r_health.status_code == 200
        assert r_health.json()["status"] == "healthy"
        assert r_api_health.status_code == 200

        # Verify security headers on responses
        assert r_health.headers["X-Content-Type-Options"] == "nosniff"
        assert r_health.headers["X-Frame-Options"] == "SAMEORIGIN"
        assert r_health.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
        assert r_health.headers["Content-Security-Policy"] == PORTAL_CSP
        assert r_health.headers.get("X-Request-Id")

        # /ready -> 200 OK when DB healthy
        r_ready = client.get("/ready")
        assert r_ready.status_code == 200
        assert r_ready.json()["status"] == "ready"
        assert r_ready.json()["database"] == "ok"

        # /ready -> 503 when DB fails
        with patch.object(ui_app_mod, "get_engine", side_effect=RuntimeError("DB down")):
            r_down = client.get("/ready")
        assert r_down.status_code == 503
        assert r_down.json()["reason"] == "database_unavailable"

        # /ready -> 503 when settings fail
        with patch.object(ui_app_mod, "_resolve_settings", side_effect=RuntimeError("SM down")):
            r_cfg_down = client.get("/api/ready")
        assert r_cfg_down.status_code == 503
        assert r_cfg_down.json()["reason"] == "configuration_unavailable"

        # Legacy state-changing GET route /run/start is permanently removed (404)
        assert client.get("/run/start").status_code == 404


def test_unauthenticated_dev_login_cookies_logout_and_prod_404(
    temp_db_url: str, tmp_path: Path
) -> None:
    """Verify unauthenticated 401, dev /login cookies, /logout clearing, and prod 404 on /login & /logout."""
    app, _ = _build_test_app(temp_db_url, tmp_path)

    with TestClient(app) as client:
        # Unauthenticated API returns 401
        assert client.post("/api/v1/jobs", json={"top_n": 2}).status_code == 401
        assert client.get("/api/v1/approvals").status_code == 401

        # Browser GET / redirects to /login in dev
        r_root = client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
        assert r_root.status_code == 303
        assert r_root.headers["location"] == "/login"

        # GET /login renders dev selector page
        assert client.get("/login").status_code == 200

        # Invalid login email returns 401 (both form and JSON)
        assert client.post("/login", data={"email": "nobody@example.com"}).status_code == 401
        assert client.post("/login", json={"email": "nobody@example.com"}).status_code == 401

        # Valid login sets HttpOnly, SameSite=lax session cookie + CSRF cookie
        login_resp = client.post(
            "/login",
            data={"email": "somchai@example.com"},
            follow_redirects=False,
        )
        assert login_resp.status_code == 303
        set_cookie_headers = login_resp.headers.get_list("set-cookie")
        sess_cookie_hdr = next(h for h in set_cookie_headers if SESSION_COOKIE_NAME in h)
        assert "httponly" in sess_cookie_hdr.lower()
        assert "samesite=lax" in sess_cookie_hdr.lower()

        csrf_token = client.cookies.get(CSRF_COOKIE_NAME, "")
        assert csrf_token

        # Authenticated dashboard renders 200
        dash = client.get("/")
        assert dash.status_code == 200
        assert "Somchai" in dash.text

        # Logout without CSRF -> 403; with CSRF -> 303 clearing cookies
        assert client.post("/logout", follow_redirects=False).status_code == 403
        logout_resp = client.post(
            "/logout",
            data={"csrf_token": csrf_token},
            follow_redirects=False,
        )
        assert logout_resp.status_code == 303
        assert logout_resp.headers["location"] == "/login"
        assert client.get("/api/v1/approvals").status_code == 401

    # In prod mode, /login and /logout MUST return 404
    prod_app, _ = _build_test_app(temp_db_url, tmp_path, settings=_prod_settings(temp_db_url))
    with TestClient(prod_app) as prod_client:
        assert prod_client.get("/login").status_code == 404
        assert prod_client.post("/login", data={"email": "somchai@example.com"}).status_code == 404
        assert prod_client.post("/logout").status_code == 404


def test_iap_jwt_and_oidc_bearer_authentication_paths(temp_db_url: str, tmp_path: Path) -> None:
    """Verify IAP JWT, OIDC Bearer, invalid issuer/token 401, unregistered user 403, and dev header."""
    prod_settings = _prod_settings(temp_db_url)
    prod_app, _ = _build_test_app(temp_db_url, tmp_path, settings=prod_settings)

    with TestClient(prod_app) as client:
        # Unauthenticated in prod -> 401 (even if X-Dev-User-Email header is spoofed!)
        assert (
            client.get(
                "/api/v1/approvals",
                headers={DEV_USER_EMAIL_HEADER: "somchai@example.com"},
            ).status_code
            == 401
        )

        # Valid IAP JWT mapped to active SDR -> 200
        with patch(
            "google.oauth2.id_token.verify_token",
            return_value={
                "iss": "https://cloud.google.com/iap",
                "email": "somchai@example.com",
            },
        ):
            r_iap = client.get(
                "/api/v1/approvals",
                headers={IAP_JWT_HEADER: "valid.iap.jwt"},
            )
        assert r_iap.status_code == 200
        assert r_iap.json()["sdr_id"] == "sdr_001"

        # Wrong IAP issuer -> 401
        with patch(
            "google.oauth2.id_token.verify_token",
            return_value={"iss": "https://evil.example.com", "email": "somchai@example.com"},
        ):
            r_bad_iss = client.get(
                "/api/v1/approvals",
                headers={IAP_JWT_HEADER: "bad.issuer.jwt"},
            )
        assert r_bad_iss.status_code == 401

        # Valid IAP JWT for unregistered email -> 403
        with patch(
            "google.oauth2.id_token.verify_token",
            return_value={
                "iss": "https://cloud.google.com/iap",
                "email": "stranger@example.com",
            },
        ):
            r_unreg = client.get(
                "/api/v1/approvals",
                headers={IAP_JWT_HEADER: "valid.stranger.jwt"},
            )
        assert r_unreg.status_code == 403

        # Valid OIDC Bearer token -> 200
        with patch(
            "google.oauth2.id_token.verify_oauth2_token",
            return_value={"email": "kevin@example.com"},
        ):
            r_oidc = client.get(
                "/api/v1/approvals",
                headers={"Authorization": "Bearer valid.oidc.token"},
            )
        assert r_oidc.status_code == 200
        assert r_oidc.json()["sdr_id"] == "sdr_002"

        # Invalid OIDC Bearer token -> 401
        with patch(
            "google.oauth2.id_token.verify_oauth2_token",
            side_effect=ValueError("expired"),
        ):
            r_bad_oidc = client.get(
                "/api/v1/approvals",
                headers={"Authorization": "Bearer expired.token"},
            )
        assert r_bad_oidc.status_code == 401


def test_csrf_rejection_and_cross_sdr_rbac_enforcement(
    auth_client: TestClient, temp_db_url: str
) -> None:
    """Verify missing/bad CSRF returns 403 and sdr_001 cannot access sdr_002 resources (403)."""
    # Missing & invalid CSRF on cookie-authenticated POST -> 403
    assert (
        auth_client.post(
            "/api/v1/jobs", json={"top_n": 2}, headers={CSRF_HEADER_NAME: ""}
        ).status_code
        == 403
    )
    assert (
        auth_client.post(
            "/api/v1/jobs", json={"top_n": 2}, headers={CSRF_HEADER_NAME: "tampered"}
        ).status_code
        == 403
    )

    # Cross-SDR RBAC: sdr_001 requesting sdr_002 resources -> 403
    assert auth_client.get("/?sdr_id=sdr_002").status_code == 403
    assert auth_client.get("/approvals?sdr_id=sdr_002").status_code == 403
    assert auth_client.get("/api/v1/approvals?sdr_id=sdr_002").status_code == 403
    assert (
        auth_client.post("/api/v1/jobs", json={"sdr_id": "sdr_002", "top_n": 2}).status_code == 403
    )

    # Seed a run + approval owned by sdr_002 and verify sdr_001 gets 403 on all endpoints
    with session_scope(temp_db_url) as session:
        session.add(PipelineRun(run_id="run_sdr2_owned", sdr_id="sdr_002", status="queued"))
        session.add(
            OutboundApproval(
                id="appr_sdr2_owned",
                run_id="run_sdr2_owned",
                sdr_id="sdr_002",
                lead_id="lead_x",
                lead_name="Bob",
                company="Snowflake",
                action_type="prospect_email",
                status="pending_approval",
                payload_json=json.dumps(
                    {"to": "bob@snowflake.example", "subject": "Hi", "body": "Body"}
                ),
            )
        )

    assert auth_client.get("/api/v1/jobs/run_sdr2_owned").status_code == 403
    assert auth_client.post("/api/v1/jobs/run_sdr2_owned/cancel").status_code == 403
    assert auth_client.get("/runs/run_sdr2_owned/briefing").status_code == 403
    assert auth_client.post("/api/v1/approvals/appr_sdr2_owned/approve").status_code == 403
    assert auth_client.post("/api/v1/approvals/appr_sdr2_owned/reject").status_code == 403


def test_jobs_sse_briefing_csp_and_approvals_xss_approve_reject_flows(
    auth_client: TestClient, temp_db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Verify full portal lifecycle:
    - POST /api/v1/jobs (202), GET /api/v1/jobs/{id}, SSE /events?once=true, cancel
    - /runs/{id}/briefing strict CSP & sandboxed iframe on /runs/{id}
    - /approvals XSS escaping
    - approve (with edits, idempotent re-approve, suppression 403, kill-switch 403) & reject.
    """
    # 1. Enqueue job -> 202
    create_resp = auth_client.post(
        "/api/v1/jobs",
        json={"top_n": 3, "search_mode": "mock", "dry_run": True},
    )
    assert create_resp.status_code == 202
    run_id = create_resp.json()["run_id"]
    assert create_resp.json()["status"] == "queued"

    # 2. Get status & SSE stream (?once=true)
    status_resp = auth_client.get(f"/api/v1/jobs/{run_id}")
    assert status_resp.status_code == 200
    assert status_resp.json()["run_id"] == run_id

    with session_scope(temp_db_url) as session:
        append_run_log(session, run_id, "INFO", "Step 1 complete for alice@secret.example")

    sse_resp = auth_client.get(f"/api/v1/jobs/{run_id}/events?once=true")
    assert sse_resp.status_code == 200
    assert sse_resp.headers["content-type"].startswith("text/event-stream")
    assert "event: status" in sse_resp.text
    assert "alice@secret.example" not in sse_resp.text
    assert "[REDACTED_EMAIL]" in sse_resp.text

    # 3. Cancel job -> cancelled (and cancel again is idempotent)
    cancel_resp = auth_client.post(f"/api/v1/jobs/{run_id}/cancel")
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"

    # 4. Seed completed run with HTML briefing artifact and XSS-bearing approvals
    store: LocalArtifactStore = cast(Any, auth_client.app).state.artifact_store
    artifact_uri = store.save_html(
        "briefing_xss_test.html",
        "<!DOCTYPE html><html><body><h1>Safe Briefing</h1></body></html>",
    )
    with session_scope(temp_db_url) as session:
        session.add(
            PipelineRun(
                run_id="run_brief_done",
                sdr_id="sdr_001",
                status="pending_approval",
                briefing_artifact_uri=artifact_uri,
            )
        )
        session.add(
            OutboundApproval(
                id="appr_email_1",
                run_id="run_brief_done",
                sdr_id="sdr_001",
                lead_id="lead_1",
                lead_name="<script>alert(1)</script> Alice",
                company="Stripe",
                action_type="prospect_email",
                status="pending_approval",
                payload_json=json.dumps(
                    {
                        "to": "alice@stripe-demo.example",
                        "subject": "Initial Subject <script>alert(2)</script>",
                        "body": "Initial body",
                    }
                ),
            )
        )
        session.add(
            OutboundApproval(
                id="appr_email_suppressed",
                run_id="run_brief_done",
                sdr_id="sdr_001",
                lead_id="lead_2",
                lead_name="Blocked User",
                company="Snowflake",
                action_type="prospect_email",
                status="pending_approval",
                payload_json=json.dumps(
                    {
                        "to": "blocked@snowflake-demo.example",
                        "subject": "Hello",
                        "body": "Body",
                    }
                ),
            )
        )
        session.add(
            OutboundApproval(
                id="appr_cal_kill",
                run_id="run_brief_done",
                sdr_id="sdr_001",
                lead_id="lead_3",
                lead_name="Kill Switch Lead",
                company="Datadog",
                action_type="calendar_schedule",
                status="pending_approval",
                payload_json=json.dumps(
                    {
                        "lead_name": "Kill Switch Lead",
                        "email_subject": "Follow-up",
                        "deal_value": 50000.0,
                        "sdr_timezone": "Asia/Bangkok",
                    }
                ),
            )
        )
        session.add(
            OutboundApproval(
                id="appr_reject_me",
                run_id="run_brief_done",
                sdr_id="sdr_001",
                lead_id="lead_4",
                lead_name="Reject Lead",
                company="GitLab",
                action_type="prospect_email",
                status="pending_approval",
                payload_json=json.dumps(
                    {
                        "to": "reject@gitlab-demo.example",
                        "subject": "Hi",
                        "body": "Body",
                    }
                ),
            )
        )

    # Dashboard `/` embeds the briefing inside a sandboxed iframe & `/runs/{id}/briefing` has strict CSP
    dash_resp = auth_client.get("/")
    assert dash_resp.status_code == 200
    assert 'sandbox="allow-same-origin"' in dash_resp.text
    assert "/runs/run_brief_done/briefing" in dash_resp.text

    # /runs/{id} console page renders run details cleanly
    console_resp = auth_client.get("/runs/run_brief_done")
    assert console_resp.status_code == 200
    assert "run_brief_done" in console_resp.text

    # Invalid run_id returns 400; nonexistent run_id returns 404
    assert auth_client.get("/api/v1/jobs/bad..id").status_code == 400
    assert auth_client.get("/api/v1/jobs/run_does_not_exist").status_code == 404

    briefing_resp = auth_client.get("/runs/run_brief_done/briefing")
    assert briefing_resp.status_code == 200
    assert briefing_resp.headers["Content-Security-Policy"] == BRIEFING_IFRAME_CSP
    assert "Safe Briefing" in briefing_resp.text

    # /approvals escapes <script> tags cleanly
    appr_page = auth_client.get("/approvals")
    assert appr_page.status_code == 200
    assert "<script>alert(1)</script>" not in appr_page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in appr_page.text

    # Approve with edited_subject and edited_body + idempotent re-approve
    approve_resp = auth_client.post(
        "/api/v1/approvals/appr_email_1/approve",
        json={"edited_subject": "Edited Subject", "edited_body": "Edited Body Text"},
    )
    assert approve_resp.status_code == 200
    body_json = approve_resp.json()
    assert body_json["status"] == "executed"
    assert body_json["subject"] == "Edited Subject"
    assert body_json["body"] == "Edited Body Text"

    reapprove_resp = auth_client.post("/api/v1/approvals/appr_email_1/approve")
    assert reapprove_resp.status_code == 200
    assert reapprove_resp.json()["status"] == "executed"

    # Rejecting already-executed approval returns 409
    assert auth_client.post("/api/v1/approvals/appr_email_1/reject").status_code == 409

    # Register suppression -> subsequent approve returns 403
    sup_resp = auth_client.post(
        "/api/v1/suppression",
        json={"email": "blocked@snowflake-demo.example", "reason": "opt_out"},
    )
    assert sup_resp.status_code == 201
    sup_approve = auth_client.post("/api/v1/approvals/appr_email_suppressed/approve")
    assert sup_approve.status_code == 403

    # Kill switch blocks approval execution with 403
    monkeypatch.setenv("EMERGENCY_KILL_SWITCH", "true")
    config.clear_settings_cache()
    kill_resp = auth_client.post("/api/v1/approvals/appr_cal_kill/approve")
    assert kill_resp.status_code == 403
    monkeypatch.setenv("EMERGENCY_KILL_SWITCH", "false")
    config.clear_settings_cache()

    # Reject pending approval succeeds (and re-approving rejected returns 409)
    rej_resp = auth_client.post(
        "/api/v1/approvals/appr_reject_me/reject",
        json={"reason": "Not a fit"},
    )
    assert rej_resp.status_code == 200
    assert rej_resp.json()["status"] == "rejected"
    assert auth_client.post("/api/v1/approvals/appr_reject_me/approve").status_code == 409


def test_crm_import_csv_and_json_and_rate_limiting(
    auth_client: TestClient, sample_leads_csv: Path
) -> None:
    """Verify /api/v1/crm/import accepts multipart CSV and JSON leads and rate limiter triggers 429."""
    # 1. Multipart CSV import
    csv_bytes = sample_leads_csv.read_bytes()
    csv_resp = auth_client.post(
        "/api/v1/crm/import",
        files={"file": ("leads.csv", csv_bytes, "text/csv")},
    )
    assert csv_resp.status_code == 200
    assert csv_resp.json()["imported"] == 4

    # Empty CSV returns 400
    empty_resp = auth_client.post(
        "/api/v1/crm/import",
        files={"file": ("empty.csv", b"", "text/csv")},
    )
    assert empty_resp.status_code == 400

    # 2. JSON leads import (with 1 valid + 1 invalid row warning)
    json_resp = auth_client.post(
        "/api/v1/crm/import",
        json={
            "leads": [
                {
                    "id": "json_lead_1",
                    "name": "Json Lead",
                    "company": "GitLab",
                    "email": "json@gitlab-test.example",
                    "deal_value": 75000.0,
                    "deal_stage": "proposal",
                    "last_contact_date": "2026-12-23",
                },
                {
                    "id": "",
                    "name": "Broken",
                    "company": "BadCo",
                    "email": "not-an-email",
                    "deal_value": -10,
                    "deal_stage": "bad",
                    "last_contact_date": "bad",
                },
            ]
        },
    )
    assert json_resp.status_code == 200
    assert json_resp.json()["imported"] == 1
    assert len(json_resp.json()["warnings"]) == 1

    # 3. Rate limiting returns 429 with Retry-After header
    cast(Any, auth_client.app).state.job_rate_limiter = SlidingWindowRateLimiter(
        max_requests=2, window_seconds=60
    )
    assert auth_client.post("/api/v1/jobs", json={"top_n": 1}).status_code == 202
    assert auth_client.post("/api/v1/jobs", json={"top_n": 1}).status_code == 202
    r_429 = auth_client.post("/api/v1/jobs", json={"top_n": 1})
    assert r_429.status_code == 429
    assert int(r_429.headers["Retry-After"]) >= 1


def test_internal_tasks_execute_dev_and_prod_oidc(
    temp_db_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify /internal/tasks/execute enforces internal token in dev and OIDC SA in prod."""
    monkeypatch.setenv("INTERNAL_TASK_TOKEN", "dev-internal-secret-token")
    dev_app, _ = _build_test_app(temp_db_url, tmp_path)

    fake_result = {
        "run_id": "task_run_001",
        "sdr_id": "sdr_001",
        "status": "pending_approval",
        "briefing_mode": "mock",
        "pending_approval_ids": ["a1", "a2"],
        "stage_counts": {"ranked_leads": 1},
    }

    with TestClient(dev_app) as client:
        # Unauthenticated -> 401
        assert client.post("/internal/tasks/execute", json={"sdr_id": "sdr_001"}).status_code == 401

        # Valid dev internal header executes pipeline
        with patch.object(
            ui_app_mod, "_execute_internal_pipeline_sync", return_value=fake_result
        ) as mock_exec:
            resp = client.post(
                "/internal/tasks/execute",
                json={"run_id": "task_run_001", "sdr_id": "sdr_001", "params": {"top_n": 1}},
                headers={INTERNAL_TASK_TOKEN_HEADER: "dev-internal-secret-token"},
            )
        assert resp.status_code == 200
        assert resp.json()["run_id"] == "task_run_001"
        assert resp.json()["pending_approvals_count"] == 2
        assert mock_exec.call_count == 1

    # Prod OIDC verification: missing token -> 401, wrong SA -> 403, matching SA -> 200
    prod_settings = _prod_settings(temp_db_url)
    prod_app, _ = _build_test_app(temp_db_url, tmp_path, settings=prod_settings)

    with TestClient(prod_app) as prod_client:
        assert (
            prod_client.post("/internal/tasks/execute", json={"sdr_id": "sdr_001"}).status_code
            == 401
        )

        with patch(
            "google.oauth2.id_token.verify_oauth2_token",
            return_value={"email": "wrong-sa@proj.iam.gserviceaccount.com"},
        ):
            r_wrong_sa = prod_client.post(
                "/internal/tasks/execute",
                json={"sdr_id": "sdr_001"},
                headers={"Authorization": "Bearer prod.oidc.tok"},
            )
        assert r_wrong_sa.status_code == 403

        with (
            patch(
                "google.oauth2.id_token.verify_oauth2_token",
                return_value={"email": "tasks-invoker@proj.iam.gserviceaccount.com"},
            ),
            patch.object(ui_app_mod, "_execute_internal_pipeline_sync", return_value=fake_result),
        ):
            r_ok = prod_client.post(
                "/internal/tasks/execute",
                json={"sdr_id": "sdr_001"},
                headers={"Authorization": "Bearer prod.oidc.tok"},
            )
        assert r_ok.status_code == 200


def test_auth_cookie_and_csrf_token_helpers_and_admin_access(
    temp_db_url: str, tmp_path: Path
) -> None:
    """Verify cookie/CSRF crypto helpers and admin role bypassing cross-SDR RBAC."""
    init_db(temp_db_url)
    with session_scope(temp_db_url) as session:
        session.add(
            SDRUser(
                sdr_id="admin_001",
                email="admin@example.com",
                name="Admin User",
                role="admin",
                timezone="UTC",
                style_json="{}",
                is_active=True,
            )
        )

    app, _ = _build_test_app(temp_db_url, tmp_path)
    with TestClient(app) as client:
        # Admin can view sdr_002 approvals cleanly
        r_admin = client.get(
            "/api/v1/approvals?sdr_id=sdr_002",
            headers={DEV_USER_EMAIL_HEADER: "admin@example.com"},
        )
        assert r_admin.status_code == 200
        assert r_admin.json()["sdr_id"] == "sdr_002"

    # Unit checks for cookie & CSRF helpers
    from security.auth import AuthUser

    user = AuthUser(email="a@example.com", sdr_id="sdr_001", name="A", role="sdr")
    signed = create_session_cookie(user, "secret-key")
    assert parse_session_cookie(signed, "secret-key") == user
    assert parse_session_cookie(signed, "wrong-key") is None
    assert parse_session_cookie("", "secret-key") is None

    tok = generate_csrf_token("sess_abc", "secret-key")
    assert verify_csrf_token(tok, "sess_abc", "secret-key") is True
    assert verify_csrf_token(tok, "sess_other", "secret-key") is False
    assert verify_csrf_token(tok, "sess_abc", "wrong-key") is False


def test_google_web_oauth_connect_callback_status_and_disconnect(
    temp_db_url: str, tmp_path: Path
) -> None:
    """Verify Google Web OAuth PKCE connect -> callback -> encrypted DB store -> disconnect flow."""
    from urllib.parse import parse_qs, urlparse

    from cryptography.fernet import Fernet
    from pydantic import SecretStr

    secret_file = tmp_path / "client_secret.json"
    secret_file.write_text(
        json.dumps(
            {
                "web": {
                    "client_id": "test-client-id.apps.googleusercontent.com",
                    "client_secret": "test-client-secret",
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            }
        ),
        encoding="utf-8",
    )
    fernet_key = Fernet.generate_key().decode("ascii")
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        app_env="dev",
        database_url=SecretStr(temp_db_url),
        gmail_credentials_path=str(secret_file),
        token_encryption_key=SecretStr(fernet_key),
    )
    app, _ = _build_test_app(temp_db_url, tmp_path, settings=settings)

    with TestClient(app) as client:
        # Login via dev session cookie to obtain CSRF token
        r_login = client.post(
            "/login",
            data={"email": "somchai@example.com"},
            follow_redirects=False,
        )
        assert r_login.status_code == 303
        csrf_token = client.cookies.get(CSRF_COOKIE_NAME)
        assert csrf_token

        # Status initially disconnected
        r_status0 = client.get("/api/v1/oauth/status")
        assert r_status0.status_code == 200
        body0 = r_status0.json()
        assert body0["client_secret_configured"] is True
        assert body0["providers"]["google_gmail"]["connected"] is False

        # Connect without CSRF -> 403
        r_no_csrf = client.post(
            "/oauth/google/connect",
            data={"provider": "google_gmail", "sdr_id": "sdr_001"},
            follow_redirects=False,
        )
        assert r_no_csrf.status_code == 403

        # Connect with CSRF -> 303 to Google consent URL with PKCE challenge + HttpOnly state cookie
        captured_verifier: dict[str, str | None] = {}

        def _fake_build_url(
            cfg: dict[str, Any],
            scopes: list[str],
            redirect_uri: str,
            state: str,
            *,
            code_verifier: str | None = None,
        ) -> str:
            captured_verifier["value"] = code_verifier
            return f"https://accounts.google.com/o/oauth2/auth?state={state}&scope={scopes[0]}"

        with patch.object(ui_app_mod, "build_google_auth_url", side_effect=_fake_build_url):
            r_connect = client.post(
                "/oauth/google/connect",
                data={
                    "provider": "google_gmail",
                    "sdr_id": "sdr_001",
                    "csrf_token": csrf_token,
                },
                follow_redirects=False,
            )
        assert r_connect.status_code == 303
        location = r_connect.headers["location"]
        assert location.startswith("https://accounts.google.com/o/oauth2/auth")
        state_val = parse_qs(urlparse(location).query)["state"][0]
        assert state_val
        assert captured_verifier["value"] and len(captured_verifier["value"]) >= 43

        # Callback with wrong state -> rejected & cookie cleared
        r_bad_state = client.get(
            "/oauth/google/callback?code=abc&state=tampered",
            follow_redirects=False,
        )
        assert r_bad_state.status_code == 303
        assert "oauth_error=invalid_state" in r_bad_state.headers["location"]

        # Re-initiate connect and complete callback cleanly
        with patch.object(ui_app_mod, "build_google_auth_url", side_effect=_fake_build_url):
            r_connect2 = client.post(
                "/oauth/google/connect",
                data={
                    "provider": "google_gmail",
                    "sdr_id": "sdr_001",
                    "csrf_token": csrf_token,
                },
                follow_redirects=False,
            )
        state_val2 = parse_qs(urlparse(r_connect2.headers["location"]).query)["state"][0]
        verifier2 = captured_verifier["value"]

        exchanged_verifiers: list[str | None] = []

        def _fake_exchange(
            cfg: dict[str, Any],
            scopes: list[str],
            redirect_uri: str,
            code: str,
            *,
            code_verifier: str | None = None,
        ) -> dict[str, Any]:
            exchanged_verifiers.append(code_verifier)
            return {
                "token": "synthetic_live_gmail_token",
                "refresh_token": "synthetic_refresh_token",
                "scopes": scopes,
            }

        with patch.object(ui_app_mod, "exchange_code_for_token", side_effect=_fake_exchange):
            r_cb = client.get(
                f"/oauth/google/callback?code=google_auth_code_123&state={state_val2}",
                follow_redirects=False,
            )
        assert r_cb.status_code == 303
        assert "oauth_connected=google_gmail" in r_cb.headers["location"]
        assert exchanged_verifiers == [verifier2]

        # Status now connected & Dashboard shows Connected
        r_status1 = client.get("/api/v1/oauth/status")
        assert r_status1.status_code == 200
        assert r_status1.json()["providers"]["google_gmail"]["connected"] is True
        r_dash = client.get("/?oauth_connected=google_gmail")
        assert r_dash.status_code == 200
        assert "Connected Gmail (Send)" in r_dash.text

        # Disconnect with CSRF removes encrypted token
        r_disc = client.post(
            "/oauth/google/disconnect",
            data={
                "provider": "google_gmail",
                "sdr_id": "sdr_001",
                "csrf_token": csrf_token,
            },
            follow_redirects=False,
        )
        assert r_disc.status_code == 303
        assert "oauth_disconnected=google_gmail" in r_disc.headers["location"]
        assert (
            client.get("/api/v1/oauth/status").json()["providers"]["google_gmail"]["connected"]
            is False
        )

    # Configured BRIEFING_RECIPIENT_EMAIL takes precedence over seeded @example.com SDR email
    custom_settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        app_env="dev",
        database_url=SecretStr(temp_db_url),
        briefing_recipient_email="sales-ops@gmail.com",
        allowed_briefing_domains=["gmail.com"],
    )
    app2, _ = _build_test_app(temp_db_url, tmp_path, settings=custom_settings)
    with TestClient(app2) as client2:
        r_login2 = client2.post(
            "/login",
            data={"email": "somchai@example.com"},
            follow_redirects=False,
        )
        assert r_login2.status_code == 303
        csrf2 = client2.cookies.get(CSRF_COOKIE_NAME)
        assert csrf2
        r_dash2 = client2.get("/")
        assert r_dash2.status_code == 200
        assert 'value="sales-ops@gmail.com"' in r_dash2.text
        r_job2 = client2.post(
            "/api/v1/jobs",
            json={"top_n": 1},
            headers={CSRF_HEADER_NAME: csrf2},
        )
        assert r_job2.status_code == 202
