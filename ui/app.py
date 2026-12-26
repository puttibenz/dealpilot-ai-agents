"""
Hardened Stateless FastAPI Web Portal, HITL Approval API, SSE Log Console,
and Internal Cloud Tasks / Cloud Scheduler Webhook for DealPilot AI Agents.

- Zero inline HTML/CSS/JS strings (strict Jinja2 autoescaping in `ui/templates/`)
- Zero global mutable process/file state (all state persisted in PostgreSQL/SQLite & ArtifactStore)
- Zero state-changing GET routes
- Defense-in-depth: Security headers + CSP, IAP/OIDC/Dev Session AuthN, SDR RBAC,
  session-bound CSRF protection, sliding-window rate limiting, PII-redacted logging.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import inspect
import json
import os
import secrets
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlencode, urlparse

import jinja2
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import case, func, select, text
from sqlalchemy.orm import Session

import main as pipeline_main
from config import PROJECT_ROOT, Settings, get_settings
from db.models import LeadRecord, OutboundApproval, PipelineRun, RunLog, SDRUser
from db.session import (
    append_run_log,
    get_engine,
    init_db,
    reset_engine_cache,
    session_scope,
)
from models.schemas import (
    ApprovalActionType,
    ApprovalStatus,
    IntegrationError,
    Lead,
    PipelineRunStatus,
)
from security.auth import (
    IAP_JWT_HEADER,
    SESSION_COOKIE_NAME,
    AuthUser,
    SlidingWindowRateLimiter,
    create_session_cookie,
    generate_csrf_token,
    get_current_user,
    require_sdr_access,
    verify_csrf_token,
    verify_internal_task_oidc,
)
from security.paths import validate_identifier
from security.policies import PolicyViolationError, assert_briefing_recipient_allowed
from services.approval_service import (
    add_suppression,
    approve_and_execute,
    record_audit_event,
    reject_approval,
)
from services.artifact_store import get_artifact_store
from services.crm_repository import PostgresCRMRepository
from services.job_queue import PostgresJobQueue, get_job_dispatcher
from services.oauth_store import (
    OAuthTokenStore,
    build_google_auth_url,
    exchange_code_for_token,
    generate_pkce_code_verifier,
    load_google_client_config,
)
from tools.calendar_tools import CALENDAR_SCOPES, GMAIL_SCOPES
from utils.logging import (
    clear_log_context,
    configure_logging,
    log_error,
    log_info,
    log_warning,
    mask_pii,
    set_log_context,
)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_JINJA_ENV = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=True,
)
templates = Jinja2Templates(env=_JINJA_ENV)

CSRF_COOKIE_NAME = "dealpilot_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"
OAUTH_STATE_COOKIE_NAME = "dealpilot_oauth_state"
_OAUTH_STATE_TTL_SECONDS = 600
_OAUTH_PROVIDER_SCOPES: dict[str, list[str]] = {
    "google_gmail": list(GMAIL_SCOPES),
    "google_calendar": list(CALENDAR_SCOPES),
}
_OAUTH_PROVIDER_LABELS: dict[str, str] = {
    "google_gmail": "Gmail (Send)",
    "google_calendar": "Google Calendar (Events)",
}
_OAUTH_FLASH_ERRORS: dict[str, str] = {
    "missing_client_secret": (
        "Google OAuth client secret file not found. Place your Web OAuth JSON at "
        "credentials/client_secret.json (or set GMAIL_CREDENTIALS_PATH)."
    ),
    "invalid_client_secret": (
        "Google OAuth client secret JSON is invalid. Download a Web application OAuth client JSON "
        "from Google Cloud Console."
    ),
    "invalid_provider": "Unsupported OAuth provider requested.",
    "google_denied": "Google authorization was cancelled or denied.",
    "invalid_state": "OAuth state check failed or expired. Please try connecting again.",
    "exchange_failed": (
        "Google token exchange failed. Verify the Authorized Redirect URI in Google Cloud Console "
        "and try again."
    ),
}

PORTAL_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-src 'self'; "
    "frame-ancestors 'self'; "
    "base-uri 'self'; "
    "form-action 'self' https://accounts.google.com"
)
BRIEFING_IFRAME_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'"
)

_TERMINAL_RUN_STATUSES = frozenset(
    {
        PipelineRunStatus.COMPLETED.value,
        PipelineRunStatus.PENDING_APPROVAL.value,
        PipelineRunStatus.FAILED.value,
        PipelineRunStatus.CANCELLED.value,
    }
)
_MAX_CSV_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MiB cap on CSV uploads
_SSE_POLL_INTERVAL_SECONDS = 0.5
_SSE_HEARTBEAT_TICKS = 20

CurrentUser = Annotated[AuthUser, Depends(get_current_user)]
InternalTaskClaims = Annotated[dict[str, Any], Depends(verify_internal_task_oidc)]


class CreateJobRequest(BaseModel):
    """Validated payload for enqueueing a DealPilot pipeline run."""

    sdr_id: str | None = None
    search_mode: Literal["auto", "live", "mock"] = "auto"
    top_n: int = Field(default=5, ge=1, le=50)
    dry_run: bool = False
    auto_send_briefing: bool | None = None
    recipient_email: str | None = None
    use_mcp: bool = False


class ApproveActionRequest(BaseModel):
    """Optional inline edits submitted when approving an outbound HITL item."""

    edited_subject: str | None = Field(default=None, max_length=200)
    edited_body: str | None = Field(default=None, max_length=10000)


class RejectActionRequest(BaseModel):
    """Optional rejection rationale for an outbound HITL item."""

    reason: str = Field(default="", max_length=500)


class SuppressionRequest(BaseModel):
    """Payload to register an opt-out email in the global suppression list."""

    email: str = Field(min_length=3, max_length=254)
    reason: str = Field(default="manual_opt_out", max_length=500)
    source: str = Field(default="web_ui", max_length=64)


class InternalTaskRequest(BaseModel):
    """Payload received from Cloud Tasks or Cloud Scheduler on `/internal/tasks/execute`."""

    run_id: str | None = None
    sdr_id: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    trace_id: str | None = None


def _resolve_settings(request: Request) -> Settings:
    app_settings = getattr(getattr(request.app, "state", None), "settings", None)
    if isinstance(app_settings, Settings):
        return app_settings
    return get_settings()


def _resolve_db_url(request: Request) -> str | None:
    db_url = getattr(getattr(request.app, "state", None), "database_url", None)
    return str(db_url) if db_url else None


def _oauth_state_fernet(secret: str) -> Fernet:
    key_material = hashlib.sha256(f"dealpilot-oauth-state-v1:{secret}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key_material))


def _seal_oauth_state(payload: dict[str, Any], secret: str) -> str:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return _oauth_state_fernet(secret).encrypt(raw).decode("ascii")


def _unseal_oauth_state(token: str, secret: str) -> dict[str, Any] | None:
    if not token or not token.strip():
        return None
    try:
        raw = _oauth_state_fernet(secret).decrypt(
            token.strip().encode("ascii"), ttl=_OAUTH_STATE_TTL_SECONDS
        )
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (InvalidToken, ValueError, UnicodeDecodeError):
        return None


def _google_client_secret_exists(settings: Settings) -> bool:
    raw_path = (settings.gmail_credentials_path or "").strip()
    if not raw_path:
        return False
    path = Path(raw_path)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.is_file()


def _build_oauth_redirect_uri(request: Request) -> str:
    uri = str(request.url_for("google_oauth_callback"))
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    if forwarded_proto == "https" and uri.startswith("http://"):
        return "https://" + uri[len("http://") :]
    return uri


def _dashboard_redirect_url(
    sdr_id: str | None = None,
    **params: str,
) -> str:
    query: dict[str, str] = {}
    if sdr_id:
        query["sdr_id"] = sdr_id
    for key, val in params.items():
        if val:
            query[key] = val
    return "/?" + urlencode(query) if query else "/"


def _resolve_default_briefing_recipient(settings: Settings, sdr_email: str | None) -> str:
    """Prefer an explicitly configured BRIEFING_RECIPIENT_EMAIL over seeded example.com SDR emails."""
    configured = (settings.briefing_recipient_email or "").strip()
    sdr_clean = (sdr_email or "").strip()
    if configured and configured.lower() != "sdr@example.com":
        return configured
    return sdr_clean or configured


def _session_cookie_csrf_subject(raw_cookie: str) -> str:
    digest = hashlib.sha256(raw_cookie.encode("utf-8")).hexdigest()[:32]
    return f"sess:{digest}"


def _csrf_subject_for_request(request: Request, user: AuthUser) -> str:
    raw_cookie = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
    if raw_cookie:
        return _session_cookie_csrf_subject(raw_cookie)
    return f"user:{user.sdr_id}:{user.email.strip().lower()}"


def _issue_csrf_for_request(request: Request, user: AuthUser, settings: Settings) -> str:
    subject = _csrf_subject_for_request(request, user)
    return generate_csrf_token(subject, settings.session_secret_key_value)


def _is_bearer_auth(request: Request) -> bool:
    auth_header = request.headers.get("Authorization", "").strip()
    scheme, _, token = auth_header.partition(" ")
    return scheme.lower() == "bearer" and bool(token.strip())


def _is_same_origin(request: Request) -> bool:
    origin = request.headers.get("Origin", "").strip()
    if not origin:
        return True
    parsed_origin = urlparse(origin)
    req_host = (request.headers.get("Host") or request.url.netloc or "").strip().lower()
    if not req_host:
        return False
    return parsed_origin.netloc.lower() == req_host


def _verify_csrf_if_required(
    request: Request,
    user: AuthUser,
    settings: Settings,
    *,
    form_token: str | None = None,
) -> None:
    """
    Enforce signed CSRF validation whenever cookie authentication is used,
    whenever a CSRF token is explicitly supplied, or on cross-origin/form IAP submits.
    """
    has_session_cookie = bool(request.cookies.get(SESSION_COOKIE_NAME, "").strip())
    has_bearer = _is_bearer_auth(request)
    has_iap = bool(request.headers.get(IAP_JWT_HEADER, "").strip())
    provided_token = request.headers.get(CSRF_HEADER_NAME, "").strip() or (form_token or "").strip()

    cookie_auth_active = has_session_cookie and not has_bearer and not has_iap
    content_type = (request.headers.get("Content-Type") or "").lower()
    is_simple_form = content_type.startswith(
        "application/x-www-form-urlencoded"
    ) or content_type.startswith("multipart/form-data")
    iap_browser_form = (
        has_iap and not has_bearer and (is_simple_form or not _is_same_origin(request))
    )

    if not cookie_auth_active and not iap_browser_form and not provided_token:
        return

    if not provided_token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing CSRF token.",
        )

    subject = _csrf_subject_for_request(request, user)
    if not verify_csrf_token(provided_token, subject, settings.session_secret_key_value):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or expired CSRF token.",
        )


def _wants_html_browser_redirect(request: Request, settings: Settings) -> bool:
    if settings.app_env != "dev":
        return False
    if request.method.upper() != "GET":
        return False
    accept = (request.headers.get("Accept") or "").lower()
    return "text/html" in accept


def _authenticate_html_page(request: Request) -> AuthUser | RedirectResponse:
    settings = _resolve_settings(request)
    try:
        return get_current_user(request)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED and _wants_html_browser_redirect(
            request, settings
        ):
            return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
        raise


def _parse_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def _validate_safe_id(value: str, field_name: str) -> str:
    try:
        return validate_identifier(value, field_name=field_name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid {field_name}.",
        ) from exc


def _count_pending_approvals(session: Session, sdr_id: str, *, run_id: str | None = None) -> int:
    stmt = select(func.count(OutboundApproval.id)).where(
        OutboundApproval.sdr_id == sdr_id,
        OutboundApproval.status == ApprovalStatus.PENDING_APPROVAL.value,
    )
    if run_id is not None:
        stmt = stmt.where(OutboundApproval.run_id == run_id)
    count = session.scalar(stmt)
    return int(count or 0)


def _serialize_approval(record: OutboundApproval) -> dict[str, Any]:
    payload = _parse_json_dict(record.payload_json)
    result = _parse_json_dict(record.result_json) if record.result_json else None
    subject = str(payload.get("subject") or payload.get("email_subject") or "")
    body = str(payload.get("body") or "")
    proposed_events = (
        payload.get("proposed_events") if isinstance(payload.get("proposed_events"), list) else []
    )
    return {
        "id": record.id,
        "run_id": record.run_id,
        "sdr_id": record.sdr_id,
        "lead_id": record.lead_id,
        "lead_name": record.lead_name,
        "company": record.company,
        "action_type": record.action_type,
        "status": record.status,
        "subject": subject,
        "body": body,
        "to": str(payload.get("to") or ""),
        "opening_hook": str(payload.get("opening_hook") or ""),
        "personalization_notes": str(payload.get("personalization_notes") or ""),
        "deal_value": payload.get("deal_value"),
        "sdr_timezone": str(payload.get("sdr_timezone") or "Asia/Bangkok"),
        "proposed_events": proposed_events,
        "payload": payload,
        "result": result,
        "reviewed_by": record.reviewed_by,
        "reviewed_at": record.reviewed_at.isoformat() if record.reviewed_at else None,
        "executed_at": record.executed_at.isoformat() if record.executed_at else None,
        "created_at": record.created_at.isoformat(),
    }


def _resolve_artifact_store(request: Request, settings: Settings) -> Any:
    injected = getattr(getattr(request.app, "state", None), "artifact_store", None)
    if injected is not None:
        return injected
    return get_artifact_store(settings)


def _safe_artifact_exists(request: Request, settings: Settings, uri: str | None) -> bool:
    if not uri:
        return False
    try:
        return bool(_resolve_artifact_store(request, settings).exists(uri))
    except Exception:
        return False


def _setup_optional_otel(app: FastAPI) -> None:
    """Attach optional OpenTelemetry FastAPI instrumentation safely (no-op if unconfigured)."""
    if getattr(app.state, "_otel_instrumented", False):
        return
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(
            app,
            excluded_urls="health,api/health",
        )
        app.state._otel_instrumented = True
    except Exception as exc:
        log_warning("Optional OpenTelemetry FastAPI instrumentation skipped: %s", exc)


def _execute_internal_pipeline_sync(
    run_id: str,
    params: dict[str, Any],
    database_url: str | None,
) -> dict[str, Any]:
    """Thread-safe worker entrypoint executed inside `asyncio.to_thread`."""
    with session_scope(database_url) as session:
        raw_result: Any = pipeline_main.run_pipeline_job(run_id, params, db_session=session)
        resolved: Any = asyncio.run(raw_result) if inspect.iscoroutine(raw_result) else raw_result
        return dict(resolved) if isinstance(resolved, dict) else {"result": resolved}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize redacted logging, database schema/seeding, optional OTel, and clean teardown."""
    try:
        settings = getattr(app.state, "settings", None)
        if isinstance(settings, Settings):
            configure_logging(level=settings.log_level, json_format=settings.log_json)
        else:
            configure_logging()
    except Exception:
        configure_logging()

    db_url = getattr(app.state, "database_url", None)
    try:
        init_db(str(db_url) if db_url else None)
    except Exception as exc:
        log_warning("Startup database initialization deferred/failed: %s", exc)

    _setup_optional_otel(app)
    log_info("DealPilot FastAPI portal started.")
    try:
        yield
    finally:
        log_info("DealPilot FastAPI portal shutting down; disposing DB engines.")
        reset_engine_cache()


def create_app() -> FastAPI:
    """Application factory creating a hardened, stateless DealPilot FastAPI instance."""
    application = FastAPI(
        title="DealPilot AI Sales Assistant Portal",
        version="1.0.0",
        lifespan=lifespan,
    )
    application.state.job_rate_limiter = SlidingWindowRateLimiter(
        max_requests=20, window_seconds=60
    )
    application.state.approval_rate_limiter = SlidingWindowRateLimiter(
        max_requests=60, window_seconds=60
    )
    application.state.mutation_rate_limiter = SlidingWindowRateLimiter(
        max_requests=60, window_seconds=60
    )

    @application.middleware("http")
    async def security_headers_and_correlation_middleware(
        request: Request, call_next: Any
    ) -> Response:
        request_id = request.headers.get("X-Request-Id", "").strip()[:64] or uuid.uuid4().hex
        set_log_context(request_id=request_id, service="dealpilot-web")
        try:
            response: Response = await call_next(request)
        finally:
            clear_log_context()

        response.headers.setdefault("X-Request-Id", request_id)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if "Content-Security-Policy" not in response.headers:
            response.headers["Content-Security-Policy"] = PORTAL_CSP
        return response

    # ------------------------------------------------------------------
    # Health & Readiness Probes
    # ------------------------------------------------------------------

    @application.get("/health")
    @application.get("/api/health")
    def health_check() -> dict[str, str]:
        """Lightweight liveness probe: no Secret Manager RPCs and no DB queries."""
        return {
            "status": "healthy",
            "service": "dealpilot-ai-agents",
        }

    @application.get("/ready")
    @application.get("/api/ready")
    def readiness_check(request: Request) -> JSONResponse:
        """Readiness probe verifying configuration validity and DB connectivity (`SELECT 1`)."""
        try:
            settings = _resolve_settings(request)
        except Exception as exc:
            log_warning("Readiness check configuration failure: %s", exc)
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "status": "not_ready",
                    "reason": "configuration_unavailable",
                },
            )

        db_url = _resolve_db_url(request) or settings.database_url_value
        try:
            engine = get_engine(db_url)
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception as exc:
            log_warning("Readiness check database failure: %s", exc)
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "status": "not_ready",
                    "reason": "database_unavailable",
                },
            )

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "status": "ready",
                "service": "dealpilot-ai-agents",
                "database": "ok",
                "env": settings.app_env,
            },
        )

    # ------------------------------------------------------------------
    # Dev-only Local Auth Routes (strictly 404 in staging/prod)
    # ------------------------------------------------------------------

    @application.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> Response:
        settings = _resolve_settings(request)
        if settings.app_env != "dev":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Not found.",
            )
        db_url = _resolve_db_url(request)
        with session_scope(db_url) as session:
            users = list(
                session.scalars(
                    select(SDRUser)
                    .where(SDRUser.is_active.is_(True))
                    .order_by(SDRUser.sdr_id.asc())
                ).all()
            )
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "user": None,
                "csrf_token": "",
                "app_env": settings.app_env,
                "emergency_kill_switch": settings.emergency_kill_switch,
                "pending_approvals_count": 0,
                "sdr_users": users,
                "error": None,
            },
        )

    @application.post("/login")
    async def login_submit(request: Request) -> Response:
        settings = _resolve_settings(request)
        if settings.app_env != "dev":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Not found.",
            )

        content_type = (request.headers.get("Content-Type") or "").lower()
        email = ""
        is_json = "application/json" in content_type
        if is_json:
            try:
                body = await request.json()
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid JSON payload.",
                ) from exc
            if isinstance(body, dict):
                email = str(body.get("email") or "").strip().lower()
        else:
            form = await request.form()
            email = str(form.get("email") or "").strip().lower()

        db_url = _resolve_db_url(request)
        with session_scope(db_url) as session:
            record = (
                session.scalar(
                    select(SDRUser).where(
                        func.lower(SDRUser.email) == email,
                        SDRUser.is_active.is_(True),
                    )
                )
                if email
                else None
            )
            if record is None:
                if is_json:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Unknown or inactive SDR email.",
                    )
                users = list(
                    session.scalars(
                        select(SDRUser)
                        .where(SDRUser.is_active.is_(True))
                        .order_by(SDRUser.sdr_id.asc())
                    ).all()
                )
                return templates.TemplateResponse(
                    request=request,
                    name="login.html",
                    context={
                        "user": None,
                        "csrf_token": "",
                        "app_env": settings.app_env,
                        "emergency_kill_switch": settings.emergency_kill_switch,
                        "pending_approvals_count": 0,
                        "sdr_users": users,
                        "error": "No active SDR account matched that email address.",
                    },
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )

            role: Literal["sdr", "admin"] = (
                "admin" if str(record.role).strip().lower() == "admin" else "sdr"
            )
            auth_user = AuthUser(
                email=record.email,
                sdr_id=record.sdr_id,
                name=record.name,
                role=role,
            )
            record_audit_event(
                session,
                actor=auth_user.email,
                sdr_id=auth_user.sdr_id,
                action="auth.dev_login",
                resource_type="sdr_user",
                resource_id=auth_user.sdr_id,
            )

        session_cookie = create_session_cookie(auth_user, settings.session_secret_key_value)
        csrf_value = generate_csrf_token(
            _session_cookie_csrf_subject(session_cookie),
            settings.session_secret_key_value,
        )
        secure_cookie = settings.app_env != "dev"

        response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=session_cookie,
            httponly=True,
            samesite="lax",
            secure=secure_cookie,
            max_age=86400,
            path="/",
        )
        response.set_cookie(
            key=CSRF_COOKIE_NAME,
            value=csrf_value,
            httponly=False,
            samesite="lax",
            secure=secure_cookie,
            max_age=86400,
            path="/",
        )
        return response

    @application.post("/logout")
    async def logout_submit(request: Request) -> RedirectResponse:
        settings = _resolve_settings(request)
        if settings.app_env != "dev":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Not found.",
            )

        form_csrf: str | None = None
        content_type = (request.headers.get("Content-Type") or "").lower()
        if (
            "application/x-www-form-urlencoded" in content_type
            or "multipart/form-data" in content_type
        ):
            form = await request.form()
            raw_token = form.get("csrf_token")
            form_csrf = str(raw_token) if raw_token is not None else None

        try:
            user = get_current_user(request)
        except HTTPException:
            user = None

        if user is not None:
            _verify_csrf_if_required(request, user, settings, form_token=form_csrf)

        response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        response.delete_cookie(key=CSRF_COOKIE_NAME, path="/")
        return response

    # ------------------------------------------------------------------
    # Google OAuth 2.0 Web Authorization Code + PKCE (Per-SDR Encrypted)
    # ------------------------------------------------------------------

    @application.post("/oauth/google/connect")
    async def google_oauth_connect(
        request: Request,
        user: CurrentUser,
    ) -> RedirectResponse:
        settings = _resolve_settings(request)
        form = await request.form()
        raw_csrf = form.get("csrf_token")
        form_csrf = str(raw_csrf) if raw_csrf is not None else None
        _verify_csrf_if_required(request, user, settings, form_token=form_csrf)
        request.app.state.mutation_rate_limiter.check(f"oauth:{user.sdr_id}")

        provider = str(form.get("provider") or "").strip().lower()
        raw_sdr = str(form.get("sdr_id") or "").strip()
        target_sdr_id = _validate_safe_id(raw_sdr, "sdr_id") if raw_sdr else user.sdr_id
        require_sdr_access(user, target_sdr_id)

        scopes = _OAUTH_PROVIDER_SCOPES.get(provider)
        if scopes is None:
            return RedirectResponse(
                url=_dashboard_redirect_url(target_sdr_id, oauth_error="invalid_provider"),
                status_code=status.HTTP_303_SEE_OTHER,
            )

        try:
            client_config = load_google_client_config(settings.gmail_credentials_path)
        except FileNotFoundError:
            return RedirectResponse(
                url=_dashboard_redirect_url(target_sdr_id, oauth_error="missing_client_secret"),
                status_code=status.HTTP_303_SEE_OTHER,
            )
        except ValueError as exc:
            log_warning("Invalid Google OAuth client secret configuration: %s", exc)
            return RedirectResponse(
                url=_dashboard_redirect_url(target_sdr_id, oauth_error="invalid_client_secret"),
                status_code=status.HTTP_303_SEE_OTHER,
            )

        redirect_uri = _build_oauth_redirect_uri(request)
        state_nonce = secrets.token_urlsafe(32)
        code_verifier = generate_pkce_code_verifier()
        auth_url = build_google_auth_url(
            client_config,
            scopes,
            redirect_uri,
            state_nonce,
            code_verifier=code_verifier,
        )

        sealed_state = _seal_oauth_state(
            {
                "state": state_nonce,
                "sdr_id": target_sdr_id,
                "provider": provider,
                "code_verifier": code_verifier,
                "redirect_uri": redirect_uri,
            },
            settings.session_secret_key_value,
        )
        secure_cookie = settings.app_env != "dev"
        response = RedirectResponse(url=auth_url, status_code=status.HTTP_303_SEE_OTHER)
        response.set_cookie(
            key=OAUTH_STATE_COOKIE_NAME,
            value=sealed_state,
            httponly=True,
            samesite="lax",
            secure=secure_cookie,
            max_age=_OAUTH_STATE_TTL_SECONDS,
            path="/oauth/google/callback",
        )
        return response

    @application.get("/oauth/google/callback", name="google_oauth_callback")
    async def google_oauth_callback(
        request: Request,
        code: Annotated[str | None, Query()] = None,
        state: Annotated[str | None, Query()] = None,
        error: Annotated[str | None, Query()] = None,
    ) -> Response:
        auth_result = _authenticate_html_page(request)
        if isinstance(auth_result, RedirectResponse):
            return auth_result
        user = auth_result
        settings = _resolve_settings(request)

        def _redirect_and_clear(url: str) -> RedirectResponse:
            resp = RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)
            resp.delete_cookie(key=OAUTH_STATE_COOKIE_NAME, path="/oauth/google/callback")
            return resp

        if error:
            log_warning(
                "Google OAuth callback returned error=%s for sdr_id=%s.", error, user.sdr_id
            )
            return _redirect_and_clear(_dashboard_redirect_url(oauth_error="google_denied"))

        raw_cookie = request.cookies.get(OAUTH_STATE_COOKIE_NAME, "")
        sealed_payload = _unseal_oauth_state(raw_cookie, settings.session_secret_key_value)
        if sealed_payload is None or not state or not code:
            return _redirect_and_clear(_dashboard_redirect_url(oauth_error="invalid_state"))

        expected_state = str(sealed_payload.get("state") or "")
        provider = str(sealed_payload.get("provider") or "").strip().lower()
        cookie_sdr_id = str(sealed_payload.get("sdr_id") or "").strip()
        code_verifier = str(sealed_payload.get("code_verifier") or "")
        redirect_uri = str(sealed_payload.get("redirect_uri") or "")

        if not expected_state or not hmac.compare_digest(expected_state, state):
            return _redirect_and_clear(_dashboard_redirect_url(oauth_error="invalid_state"))

        scopes = _OAUTH_PROVIDER_SCOPES.get(provider)
        if scopes is None or not cookie_sdr_id or not redirect_uri:
            return _redirect_and_clear(_dashboard_redirect_url(oauth_error="invalid_state"))

        target_sdr_id = _validate_safe_id(cookie_sdr_id, "sdr_id")
        require_sdr_access(user, target_sdr_id)

        try:
            client_config = load_google_client_config(settings.gmail_credentials_path)
            token_data = await asyncio.to_thread(
                exchange_code_for_token,
                client_config,
                scopes,
                redirect_uri,
                code,
                code_verifier=code_verifier or None,
            )
        except FileNotFoundError:
            return _redirect_and_clear(
                _dashboard_redirect_url(target_sdr_id, oauth_error="missing_client_secret")
            )
        except Exception as exc:
            log_error(
                "Google OAuth token exchange failed for sdr_id=%s provider=%s: %s",
                target_sdr_id,
                provider,
                mask_pii(str(exc)),
            )
            return _redirect_and_clear(
                _dashboard_redirect_url(target_sdr_id, oauth_error="exchange_failed")
            )

        db_url = _resolve_db_url(request)
        with session_scope(db_url) as session:
            store = OAuthTokenStore(
                session,
                encryption_key=settings.token_encryption_key_value,
                app_env=settings.app_env,
            )
            store.save_token(
                sdr_id=target_sdr_id,
                provider=provider,
                token_json=token_data,
                scopes=token_data.get("scopes") or scopes,
            )
            record_audit_event(
                session,
                actor=user.email,
                sdr_id=target_sdr_id,
                action="oauth.connected",
                resource_type="oauth_token",
                resource_id=provider,
                metadata={"provider": provider, "scopes": scopes},
            )

        return _redirect_and_clear(_dashboard_redirect_url(target_sdr_id, oauth_connected=provider))

    @application.post("/oauth/google/disconnect")
    async def google_oauth_disconnect(
        request: Request,
        user: CurrentUser,
    ) -> RedirectResponse:
        settings = _resolve_settings(request)
        form = await request.form()
        raw_csrf = form.get("csrf_token")
        form_csrf = str(raw_csrf) if raw_csrf is not None else None
        _verify_csrf_if_required(request, user, settings, form_token=form_csrf)
        request.app.state.mutation_rate_limiter.check(f"oauth:{user.sdr_id}")

        provider = str(form.get("provider") or "").strip().lower()
        raw_sdr = str(form.get("sdr_id") or "").strip()
        target_sdr_id = _validate_safe_id(raw_sdr, "sdr_id") if raw_sdr else user.sdr_id
        require_sdr_access(user, target_sdr_id)

        if provider not in _OAUTH_PROVIDER_SCOPES:
            return RedirectResponse(
                url=_dashboard_redirect_url(target_sdr_id, oauth_error="invalid_provider"),
                status_code=status.HTTP_303_SEE_OTHER,
            )

        db_url = _resolve_db_url(request)
        with session_scope(db_url) as session:
            store = OAuthTokenStore(
                session,
                encryption_key=settings.token_encryption_key_value,
                app_env=settings.app_env,
            )
            deleted = store.delete_token(target_sdr_id, provider)
            if deleted:
                record_audit_event(
                    session,
                    actor=user.email,
                    sdr_id=target_sdr_id,
                    action="oauth.disconnected",
                    resource_type="oauth_token",
                    resource_id=provider,
                    metadata={"provider": provider},
                )

        return RedirectResponse(
            url=_dashboard_redirect_url(target_sdr_id, oauth_disconnected=provider),
            status_code=status.HTTP_303_SEE_OTHER,
        )

    @application.get("/api/v1/oauth/status")
    def get_oauth_status(
        request: Request,
        user: CurrentUser,
        sdr_id: Annotated[str | None, Query()] = None,
    ) -> dict[str, Any]:
        settings = _resolve_settings(request)
        target_sdr_id = _validate_safe_id(sdr_id, "sdr_id") if sdr_id else user.sdr_id
        require_sdr_access(user, target_sdr_id)

        db_url = _resolve_db_url(request)
        with session_scope(db_url) as session:
            store = OAuthTokenStore(
                session,
                encryption_key=settings.token_encryption_key_value,
                app_env=settings.app_env,
            )
            providers = store.get_connection_status(target_sdr_id)

        return {
            "sdr_id": target_sdr_id,
            "client_secret_configured": _google_client_secret_exists(settings),
            "redirect_uri": _build_oauth_redirect_uri(request),
            "providers": providers,
        }

    # ------------------------------------------------------------------
    # Authenticated HTML Portal Pages
    # ------------------------------------------------------------------

    @application.get("/", response_class=HTMLResponse)
    def dashboard_page(
        request: Request,
        sdr_id: Annotated[str | None, Query()] = None,
        oauth_connected: Annotated[str | None, Query()] = None,
        oauth_disconnected: Annotated[str | None, Query()] = None,
        oauth_error: Annotated[str | None, Query()] = None,
    ) -> Response:
        auth_result = _authenticate_html_page(request)
        if isinstance(auth_result, RedirectResponse):
            return auth_result
        user = auth_result

        settings = _resolve_settings(request)
        target_sdr_id = _validate_safe_id(sdr_id, "sdr_id") if sdr_id else user.sdr_id
        require_sdr_access(user, target_sdr_id)

        db_url = _resolve_db_url(request)
        with session_scope(db_url) as session:
            target_sdr = session.scalar(select(SDRUser).where(SDRUser.sdr_id == target_sdr_id))
            if user.role == "admin":
                available_sdrs = list(
                    session.scalars(
                        select(SDRUser)
                        .where(SDRUser.is_active.is_(True))
                        .order_by(SDRUser.sdr_id.asc())
                    ).all()
                )
            else:
                available_sdrs = [target_sdr] if target_sdr is not None else []

            latest_briefing_run = session.scalar(
                select(PipelineRun)
                .where(
                    PipelineRun.sdr_id == target_sdr_id,
                    PipelineRun.status.in_(
                        [
                            PipelineRunStatus.COMPLETED.value,
                            PipelineRunStatus.PENDING_APPROVAL.value,
                        ]
                    ),
                    PipelineRun.briefing_artifact_uri.is_not(None),
                )
                .order_by(PipelineRun.created_at.desc())
                .limit(1)
            )

            recent_run_rows = list(
                session.scalars(
                    select(PipelineRun)
                    .where(PipelineRun.sdr_id == target_sdr_id)
                    .order_by(PipelineRun.created_at.desc())
                    .limit(15)
                ).all()
            )
            pending_count = _count_pending_approvals(session, target_sdr_id)
            leads_count = int(
                session.scalar(
                    select(func.count(LeadRecord.id)).where(LeadRecord.do_not_contact.is_(False))
                )
                or 0
            )
            oauth_status = OAuthTokenStore(
                session,
                encryption_key=settings.token_encryption_key_value,
                app_env=settings.app_env,
            ).get_connection_status(target_sdr_id)

        oauth_notice: dict[str, str] | None = None
        if oauth_connected and oauth_connected in _OAUTH_PROVIDER_LABELS:
            oauth_notice = {
                "kind": "success",
                "message": (
                    f"Connected {_OAUTH_PROVIDER_LABELS[oauth_connected]} for {target_sdr_id}. "
                    "OAuth token encrypted and stored in database."
                ),
            }
        elif oauth_disconnected and oauth_disconnected in _OAUTH_PROVIDER_LABELS:
            oauth_notice = {
                "kind": "info",
                "message": f"Disconnected {_OAUTH_PROVIDER_LABELS[oauth_disconnected]} for {target_sdr_id}.",
            }
        elif oauth_error and oauth_error in _OAUTH_FLASH_ERRORS:
            oauth_notice = {
                "kind": "error",
                "message": _OAUTH_FLASH_ERRORS[oauth_error],
            }

        has_briefing = bool(
            latest_briefing_run
            and _safe_artifact_exists(request, settings, latest_briefing_run.briefing_artifact_uri)
        )

        recent_runs: list[dict[str, Any]] = []
        for row in recent_run_rows:
            metrics = _parse_json_dict(row.metrics_json)
            recent_runs.append(
                {
                    "run_id": row.run_id,
                    "sdr_id": row.sdr_id,
                    "status": row.status,
                    "created_at": row.created_at.strftime("%Y-%m-%d %H:%M UTC"),
                    "has_briefing": bool(row.briefing_artifact_uri),
                    "latency_seconds": metrics.get("total_latency_seconds"),
                    "estimated_cost_usd": metrics.get("estimated_cost_usd"),
                }
            )

        csrf_token = _issue_csrf_for_request(request, user, settings)
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "user": user,
                "csrf_token": csrf_token,
                "app_env": settings.app_env,
                "emergency_kill_switch": settings.emergency_kill_switch,
                "target_sdr_id": target_sdr_id,
                "sdr_display_name": (target_sdr.name if target_sdr is not None else user.name),
                "available_sdrs": available_sdrs,
                "search_mode": settings.search_mode,
                "integration_mode": settings.integration_mode,
                "default_top_n": settings.default_top_n,
                "auto_send_briefing": settings.auto_send_briefing,
                "default_recipient_email": _resolve_default_briefing_recipient(
                    settings, target_sdr.email if target_sdr is not None else user.email
                ),
                "latest_briefing_run": latest_briefing_run,
                "has_briefing": has_briefing,
                "recent_runs": recent_runs,
                "pending_approvals_count": pending_count,
                "leads_count": leads_count,
                "oauth_status": oauth_status,
                "google_client_secret_configured": _google_client_secret_exists(settings),
                "gmail_credentials_path": settings.gmail_credentials_path,
                "oauth_redirect_uri": _build_oauth_redirect_uri(request),
                "oauth_notice": oauth_notice,
            },
        )

    @application.get("/runs/{run_id}/briefing", response_class=HTMLResponse)
    def run_briefing_iframe(
        request: Request,
        run_id: str,
        user: CurrentUser,
    ) -> HTMLResponse:
        clean_run_id = _validate_safe_id(run_id, "run_id")
        settings = _resolve_settings(request)
        db_url = _resolve_db_url(request)

        with session_scope(db_url) as session:
            run = session.get(PipelineRun, clean_run_id)
            if run is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Pipeline run not found.",
                )
            require_sdr_access(user, run.sdr_id)
            artifact_uri = run.briefing_artifact_uri

        if not artifact_uri:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No briefing artifact available for this run.",
            )

        try:
            html_content = _resolve_artifact_store(request, settings).read_html(artifact_uri)
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Briefing artifact not found.",
            ) from exc
        except ValueError as exc:
            log_warning("Rejected unsafe briefing artifact URI for run %s: %s", clean_run_id, exc)
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Briefing artifact unavailable.",
            ) from exc
        except Exception as exc:
            log_error("Failed reading briefing artifact for run %s: %s", clean_run_id, exc)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Unable to load briefing artifact.",
            ) from exc

        return HTMLResponse(
            content=html_content,
            headers={"Content-Security-Policy": BRIEFING_IFRAME_CSP},
        )

    @application.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_console_page(request: Request, run_id: str) -> Response:
        auth_result = _authenticate_html_page(request)
        if isinstance(auth_result, RedirectResponse):
            return auth_result
        user = auth_result

        clean_run_id = _validate_safe_id(run_id, "run_id")
        settings = _resolve_settings(request)
        db_url = _resolve_db_url(request)

        with session_scope(db_url) as session:
            run = session.get(PipelineRun, clean_run_id)
            if run is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Pipeline run not found.",
                )
            require_sdr_access(user, run.sdr_id)
            run_pending_count = _count_pending_approvals(session, run.sdr_id, run_id=run.run_id)
            pending_count = _count_pending_approvals(session, run.sdr_id)

        csrf_token = _issue_csrf_for_request(request, user, settings)
        return templates.TemplateResponse(
            request=request,
            name="run_console.html",
            context={
                "user": user,
                "csrf_token": csrf_token,
                "app_env": settings.app_env,
                "emergency_kill_switch": settings.emergency_kill_switch,
                "pending_approvals_count": pending_count,
                "run": run,
                "run_params": _parse_json_dict(run.params_json),
                "run_metrics": _parse_json_dict(run.metrics_json),
                "has_briefing": _safe_artifact_exists(request, settings, run.briefing_artifact_uri),
                "run_pending_approvals_count": run_pending_count,
            },
        )

    @application.get("/approvals", response_class=HTMLResponse)
    def approvals_page(
        request: Request,
        sdr_id: Annotated[str | None, Query()] = None,
        status_filter: Annotated[str | None, Query(alias="status")] = None,
        run_id: Annotated[str | None, Query()] = None,
    ) -> Response:
        auth_result = _authenticate_html_page(request)
        if isinstance(auth_result, RedirectResponse):
            return auth_result
        user = auth_result

        settings = _resolve_settings(request)
        target_sdr_id = _validate_safe_id(sdr_id, "sdr_id") if sdr_id else user.sdr_id
        require_sdr_access(user, target_sdr_id)
        clean_run_id = _validate_safe_id(run_id, "run_id") if run_id else None

        db_url = _resolve_db_url(request)
        with session_scope(db_url) as session:
            pending_first = case(
                (
                    OutboundApproval.status == ApprovalStatus.PENDING_APPROVAL.value,
                    0,
                ),
                else_=1,
            )
            stmt = select(OutboundApproval).where(OutboundApproval.sdr_id == target_sdr_id)
            if clean_run_id:
                stmt = stmt.where(OutboundApproval.run_id == clean_run_id)
            if status_filter and status_filter.strip().lower() != "all":
                stmt = stmt.where(OutboundApproval.status == status_filter.strip().lower())
            stmt = stmt.order_by(pending_first.asc(), OutboundApproval.created_at.desc()).limit(100)
            records = list(session.scalars(stmt).all())
            pending_count = _count_pending_approvals(session, target_sdr_id)

        serialized = [_serialize_approval(rec) for rec in records]
        pending_items = [
            item for item in serialized if item["status"] == ApprovalStatus.PENDING_APPROVAL.value
        ]
        history_items = [
            item for item in serialized if item["status"] != ApprovalStatus.PENDING_APPROVAL.value
        ]

        csrf_token = _issue_csrf_for_request(request, user, settings)
        return templates.TemplateResponse(
            request=request,
            name="approvals.html",
            context={
                "user": user,
                "csrf_token": csrf_token,
                "app_env": settings.app_env,
                "emergency_kill_switch": settings.emergency_kill_switch,
                "target_sdr_id": target_sdr_id,
                "status_filter": (status_filter or "all").strip().lower(),
                "run_id_filter": clean_run_id,
                "pending_approvals_count": pending_count,
                "pending_items": pending_items,
                "history_items": history_items,
                "action_types": {
                    "email": ApprovalActionType.PROSPECT_EMAIL.value,
                    "calendar": ApprovalActionType.CALENDAR_SCHEDULE.value,
                },
            },
        )

    # ------------------------------------------------------------------
    # Authenticated REST API (/api/v1/*)
    # ------------------------------------------------------------------

    @application.post("/api/v1/jobs", status_code=status.HTTP_202_ACCEPTED)
    def create_job(
        request: Request,
        payload: CreateJobRequest,
        user: CurrentUser,
    ) -> dict[str, Any]:
        settings = _resolve_settings(request)
        _verify_csrf_if_required(request, user, settings)
        request.app.state.job_rate_limiter.check(f"jobs:{user.sdr_id}")

        target_sdr_id = (
            _validate_safe_id(payload.sdr_id, "sdr_id") if payload.sdr_id else user.sdr_id
        )
        require_sdr_access(user, target_sdr_id)

        if settings.app_env == "prod" and payload.search_mode == "mock":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="search_mode='mock' is forbidden in prod.",
            )

        db_url = _resolve_db_url(request)
        with session_scope(db_url) as session:
            sdr_record = session.scalar(select(SDRUser).where(SDRUser.sdr_id == target_sdr_id))
            candidate_recipient = payload.recipient_email or _resolve_default_briefing_recipient(
                settings, sdr_record.email if sdr_record is not None else None
            )
            try:
                validated_recipient = assert_briefing_recipient_allowed(
                    candidate_recipient,
                    settings.allowed_briefing_domains,
                    app_env=settings.app_env,
                )
            except PolicyViolationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=str(exc),
                ) from exc

            job_params: dict[str, Any] = {
                "sdr_id": target_sdr_id,
                "search_mode": payload.search_mode,
                "top_n": payload.top_n,
                "dry_run": payload.dry_run,
                "auto_send_briefing": (
                    settings.auto_send_briefing
                    if payload.auto_send_briefing is None
                    else payload.auto_send_briefing
                ),
                "recipient_email": validated_recipient,
                "use_mcp": payload.use_mcp,
            }
            trace_id = (
                request.headers.get("X-Cloud-Trace-Context", "").split("/", 1)[0].strip() or None
            )

            try:
                dispatcher = get_job_dispatcher(settings)
                run = dispatcher.enqueue(
                    session,
                    sdr_id=target_sdr_id,
                    params=job_params,
                    actor=user.email,
                    trace_id=trace_id,
                )
            except IntegrationError as exc:
                log_error("Job dispatch failed for sdr=%s: %s", target_sdr_id, exc)
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Failed to dispatch pipeline job.",
                ) from exc

            append_run_log(
                session,
                run.run_id,
                "INFO",
                (
                    f"Pipeline run queued (sdr_id={target_sdr_id}, "
                    f"search_mode={payload.search_mode}, top_n={payload.top_n}, "
                    f"dry_run={payload.dry_run})."
                ),
            )
            return {
                "run_id": run.run_id,
                "status": run.status,
                "sdr_id": run.sdr_id,
                "created_at": run.created_at.isoformat(),
            }

    @application.get("/api/v1/jobs/{run_id}")
    def get_job_status(
        request: Request,
        run_id: str,
        user: CurrentUser,
    ) -> dict[str, Any]:
        clean_run_id = _validate_safe_id(run_id, "run_id")
        settings = _resolve_settings(request)
        db_url = _resolve_db_url(request)

        with session_scope(db_url) as session:
            run = session.get(PipelineRun, clean_run_id)
            if run is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Pipeline run not found.",
                )
            require_sdr_access(user, run.sdr_id)
            pending_approvals = _count_pending_approvals(session, run.sdr_id, run_id=run.run_id)

        briefing_available = _safe_artifact_exists(request, settings, run.briefing_artifact_uri)
        return {
            "run_id": run.run_id,
            "sdr_id": run.sdr_id,
            "status": run.status,
            "params": _parse_json_dict(run.params_json),
            "metrics": _parse_json_dict(run.metrics_json) if run.metrics_json else None,
            "briefing_available": briefing_available,
            "briefing_url": (f"/runs/{run.run_id}/briefing" if briefing_available else None),
            "pending_approval_count": pending_approvals,
            "error_message": run.error_message,
            "trace_id": run.trace_id,
            "created_at": run.created_at.isoformat(),
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        }

    @application.post("/api/v1/jobs/{run_id}/cancel")
    def cancel_job(
        request: Request,
        run_id: str,
        user: CurrentUser,
    ) -> dict[str, Any]:
        clean_run_id = _validate_safe_id(run_id, "run_id")
        settings = _resolve_settings(request)
        _verify_csrf_if_required(request, user, settings)
        request.app.state.mutation_rate_limiter.check(f"cancel:{user.sdr_id}")

        db_url = _resolve_db_url(request)
        with session_scope(db_url) as session:
            run = session.get(PipelineRun, clean_run_id)
            if run is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Pipeline run not found.",
                )
            require_sdr_access(user, run.sdr_id)
            try:
                updated = PostgresJobQueue().cancel_job(session, clean_run_id, actor=user.email)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=str(exc),
                ) from exc
            append_run_log(
                session,
                updated.run_id,
                "WARNING",
                f"Pipeline run cancelled by {user.sdr_id}.",
            )
            return {
                "run_id": updated.run_id,
                "sdr_id": updated.sdr_id,
                "status": updated.status,
                "finished_at": (updated.finished_at.isoformat() if updated.finished_at else None),
            }

    @application.get("/api/v1/jobs/{run_id}/events")
    async def stream_job_events(
        request: Request,
        run_id: str,
        user: CurrentUser,
        last_id: Annotated[int, Query(ge=0)] = 0,
        once: Annotated[bool, Query()] = False,
    ) -> StreamingResponse:
        clean_run_id = _validate_safe_id(run_id, "run_id")
        db_url = _resolve_db_url(request)

        with session_scope(db_url) as session:
            run = session.get(PipelineRun, clean_run_id)
            if run is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Pipeline run not found.",
                )
            require_sdr_access(user, run.sdr_id)

        header_last_id = request.headers.get("Last-Event-ID", "").strip()
        cursor = last_id
        if header_last_id.isdigit():
            cursor = max(cursor, int(header_last_id))

        async def event_stream() -> AsyncIterator[str]:
            nonlocal cursor
            idle_ticks = 0
            while True:
                with session_scope(db_url) as poll_session:
                    current_run = poll_session.get(PipelineRun, clean_run_id)
                    if current_run is None:
                        missing_payload = json.dumps(
                            {
                                "run_id": clean_run_id,
                                "status": "not_found",
                                "terminal": True,
                            },
                            ensure_ascii=False,
                        )
                        yield f"event: status\ndata: {missing_payload}\n\n"
                        return

                    logs = list(
                        poll_session.scalars(
                            select(RunLog)
                            .where(
                                RunLog.run_id == clean_run_id,
                                RunLog.id > cursor,
                            )
                            .order_by(RunLog.id.asc())
                            .limit(200)
                        ).all()
                    )
                    run_status = current_run.status
                    has_briefing = bool(current_run.briefing_artifact_uri)
                    error_message = current_run.error_message

                for row in logs:
                    cursor = row.id
                    idle_ticks = 0
                    log_payload = json.dumps(
                        {
                            "id": row.id,
                            "level": row.level,
                            "message": row.message,
                            "created_at": row.created_at.isoformat(),
                        },
                        ensure_ascii=False,
                    )
                    yield f"id: {row.id}\ndata: {log_payload}\n\n"

                is_terminal = run_status in _TERMINAL_RUN_STATUSES
                if is_terminal or once:
                    status_payload = json.dumps(
                        {
                            "run_id": clean_run_id,
                            "status": run_status,
                            "terminal": is_terminal,
                            "has_briefing": has_briefing,
                            "error_message": error_message,
                        },
                        ensure_ascii=False,
                    )
                    yield f"event: status\ndata: {status_payload}\n\n"
                    return

                if await request.is_disconnected():
                    return

                idle_ticks += 1
                if idle_ticks >= _SSE_HEARTBEAT_TICKS:
                    idle_ticks = 0
                    yield ": keep-alive\n\n"

                await asyncio.sleep(_SSE_POLL_INTERVAL_SECONDS)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @application.get("/api/v1/approvals")
    def list_approvals(
        request: Request,
        user: CurrentUser,
        sdr_id: Annotated[str | None, Query()] = None,
        status_filter: Annotated[str | None, Query(alias="status")] = None,
        run_id: Annotated[str | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> dict[str, Any]:
        target_sdr_id = _validate_safe_id(sdr_id, "sdr_id") if sdr_id else user.sdr_id
        require_sdr_access(user, target_sdr_id)
        clean_run_id = _validate_safe_id(run_id, "run_id") if run_id else None

        db_url = _resolve_db_url(request)
        with session_scope(db_url) as session:
            stmt = select(OutboundApproval).where(OutboundApproval.sdr_id == target_sdr_id)
            if clean_run_id:
                stmt = stmt.where(OutboundApproval.run_id == clean_run_id)
            if status_filter and status_filter.strip().lower() != "all":
                stmt = stmt.where(OutboundApproval.status == status_filter.strip().lower())
            stmt = stmt.order_by(OutboundApproval.created_at.desc()).limit(limit)
            records = list(session.scalars(stmt).all())

        approvals = [_serialize_approval(rec) for rec in records]
        return {
            "sdr_id": target_sdr_id,
            "count": len(approvals),
            "approvals": approvals,
        }

    @application.post("/api/v1/approvals/{approval_id}/approve")
    def approve_outbound_action(
        request: Request,
        approval_id: str,
        user: CurrentUser,
        body: ApproveActionRequest | None = None,
    ) -> dict[str, Any]:
        clean_id = _validate_safe_id(approval_id, "approval_id")
        settings = _resolve_settings(request)
        _verify_csrf_if_required(request, user, settings)
        request.app.state.approval_rate_limiter.check(f"approvals:{user.sdr_id}")

        db_url = _resolve_db_url(request)
        with session_scope(db_url) as session:
            existing = session.get(OutboundApproval, clean_id)
            if existing is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Outbound approval not found.",
                )
            require_sdr_access(user, existing.sdr_id)

            try:
                updated = approve_and_execute(
                    session,
                    clean_id,
                    actor=user.email,
                    edited_subject=body.edited_subject if body else None,
                    edited_body=body.edited_body if body else None,
                    settings=settings,
                )
            except PolicyViolationError as exc:
                msg = str(exc)
                code = (
                    status.HTTP_409_CONFLICT
                    if "already" in msg.lower()
                    else status.HTTP_403_FORBIDDEN
                )
                raise HTTPException(status_code=code, detail=msg) from exc
            except IntegrationError as exc:
                log_error(
                    "Outbound integration failed during approval %s: %s",
                    clean_id,
                    exc,
                )
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="External provider integration failed while executing approved action.",
                ) from exc
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=mask_pii(str(exc)),
                ) from exc

            return _serialize_approval(updated)

    @application.post("/api/v1/approvals/{approval_id}/reject")
    def reject_outbound_action(
        request: Request,
        approval_id: str,
        user: CurrentUser,
        body: RejectActionRequest | None = None,
    ) -> dict[str, Any]:
        clean_id = _validate_safe_id(approval_id, "approval_id")
        settings = _resolve_settings(request)
        _verify_csrf_if_required(request, user, settings)
        request.app.state.approval_rate_limiter.check(f"approvals:{user.sdr_id}")

        db_url = _resolve_db_url(request)
        with session_scope(db_url) as session:
            existing = session.get(OutboundApproval, clean_id)
            if existing is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Outbound approval not found.",
                )
            require_sdr_access(user, existing.sdr_id)

            try:
                updated = reject_approval(
                    session,
                    clean_id,
                    actor=user.email,
                    reason=body.reason if body else "",
                )
            except PolicyViolationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=str(exc),
                ) from exc
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=mask_pii(str(exc)),
                ) from exc

            return _serialize_approval(updated)

    @application.post("/api/v1/crm/import")
    async def import_crm_leads(
        request: Request,
        user: CurrentUser,
        sdr_id: Annotated[str | None, Query()] = None,
    ) -> dict[str, Any]:
        settings = _resolve_settings(request)
        _verify_csrf_if_required(request, user, settings)
        request.app.state.mutation_rate_limiter.check(f"crm_import:{user.sdr_id}")

        target_sdr_id = _validate_safe_id(sdr_id, "sdr_id") if sdr_id else user.sdr_id
        require_sdr_access(user, target_sdr_id)

        content_type = (request.headers.get("Content-Type") or "").lower()
        db_url = _resolve_db_url(request)

        if "multipart/form-data" in content_type:
            form = await request.form()
            form_sdr = form.get("sdr_id")
            if isinstance(form_sdr, str) and form_sdr.strip():
                target_sdr_id = _validate_safe_id(form_sdr.strip(), "sdr_id")
                require_sdr_access(user, target_sdr_id)
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="CSV file field 'file' is required.",
                )
            raw_bytes = await upload.read(_MAX_CSV_UPLOAD_BYTES + 1)
            if len(raw_bytes) > _MAX_CSV_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail="Uploaded CSV file exceeds maximum allowed size (5 MiB).",
                )
            if not raw_bytes:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Uploaded CSV file is empty.",
                )

            with session_scope(db_url) as session:
                repo = PostgresCRMRepository(session)
                try:
                    imported, warnings = repo.import_csv_bytes(raw_bytes)
                except ValueError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=mask_pii(str(exc)),
                    ) from exc
                record_audit_event(
                    session,
                    actor=user.email,
                    sdr_id=target_sdr_id,
                    action="crm.import_csv",
                    resource_type="leads",
                    resource_id=target_sdr_id,
                    metadata={"imported": imported, "warnings_count": len(warnings)},
                )
            return {"imported": imported, "warnings": warnings}

        try:
            body = await request.json()
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Expected multipart CSV upload or JSON leads payload.",
            ) from exc

        raw_leads: Any
        if isinstance(body, dict):
            if body.get("sdr_id"):
                target_sdr_id = _validate_safe_id(str(body["sdr_id"]), "sdr_id")
                require_sdr_access(user, target_sdr_id)
            raw_leads = body.get("leads")
        elif isinstance(body, list):
            raw_leads = body
        else:
            raw_leads = None

        if not isinstance(raw_leads, list):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="JSON payload must contain a 'leads' list.",
            )

        valid_leads: list[Lead] = []
        json_warnings: list[str] = []
        for idx, item in enumerate(raw_leads, start=1):
            try:
                valid_leads.append(Lead.model_validate(item))
            except ValidationError as exc:
                json_warnings.append(f"Item {idx}: {exc.errors()[0].get('msg', 'invalid lead')}")

        with session_scope(db_url) as session:
            repo = PostgresCRMRepository(session)
            imported = repo.upsert_leads(valid_leads) if valid_leads else 0
            record_audit_event(
                session,
                actor=user.email,
                sdr_id=target_sdr_id,
                action="crm.import_json",
                resource_type="leads",
                resource_id=target_sdr_id,
                metadata={"imported": imported, "warnings_count": len(json_warnings)},
            )
        return {"imported": imported, "warnings": json_warnings}

    @application.post("/api/v1/suppression", status_code=status.HTTP_201_CREATED)
    def create_suppression(
        request: Request,
        payload: SuppressionRequest,
        user: CurrentUser,
    ) -> dict[str, Any]:
        settings = _resolve_settings(request)
        _verify_csrf_if_required(request, user, settings)
        request.app.state.mutation_rate_limiter.check(f"suppression:{user.sdr_id}")

        db_url = _resolve_db_url(request)
        with session_scope(db_url) as session:
            try:
                entry = add_suppression(
                    session,
                    email=payload.email,
                    reason=payload.reason,
                    source=payload.source,
                    actor=user.email,
                    sdr_id=user.sdr_id,
                )
            except (PolicyViolationError, ValueError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=mask_pii(str(exc)),
                ) from exc
            return {
                "email": entry.email,
                "reason": entry.reason,
                "source": entry.source,
                "created_at": entry.created_at.isoformat(),
            }

    # ------------------------------------------------------------------
    # Internal Cloud Tasks / Cloud Scheduler OIDC Webhook
    # ------------------------------------------------------------------

    @application.post("/internal/tasks/execute")
    async def execute_internal_task(
        request: Request,
        payload: InternalTaskRequest,
        claims: InternalTaskClaims,
    ) -> dict[str, Any]:
        settings = _resolve_settings(request)
        db_url = _resolve_db_url(request)
        actor = str(claims.get("email") or claims.get("sub") or "internal-task")

        merged_params: dict[str, Any] = dict(payload.params or {})
        run_id: str
        sdr_id: str

        with session_scope(db_url) as session:
            if payload.run_id:
                clean_run_id = _validate_safe_id(payload.run_id, "run_id")
                existing = session.get(PipelineRun, clean_run_id)
                if existing is not None:
                    if existing.status in {
                        PipelineRunStatus.COMPLETED.value,
                        PipelineRunStatus.PENDING_APPROVAL.value,
                        PipelineRunStatus.CANCELLED.value,
                    }:
                        return {
                            "run_id": existing.run_id,
                            "sdr_id": existing.sdr_id,
                            "status": existing.status,
                            "already_terminal": True,
                        }
                    run_id = existing.run_id
                    sdr_id = existing.sdr_id
                    stored_params = _parse_json_dict(existing.params_json)
                    merged_params = {**stored_params, **merged_params}
                else:
                    sdr_id = _validate_safe_id(
                        payload.sdr_id
                        or str(merged_params.get("sdr_id") or settings.default_sdr_id),
                        "sdr_id",
                    )
                    new_run = PipelineRun(
                        run_id=clean_run_id,
                        sdr_id=sdr_id,
                        status=PipelineRunStatus.QUEUED.value,
                        params_json=json.dumps(merged_params, ensure_ascii=False, default=str),
                        trace_id=payload.trace_id,
                    )
                    session.add(new_run)
                    session.flush()
                    run_id = new_run.run_id
            else:
                sdr_id = _validate_safe_id(
                    payload.sdr_id or str(merged_params.get("sdr_id") or settings.default_sdr_id),
                    "sdr_id",
                )
                merged_params.setdefault("sdr_id", sdr_id)
                queued = PostgresJobQueue().enqueue(
                    session,
                    sdr_id=sdr_id,
                    params=merged_params,
                    actor=actor,
                    trace_id=payload.trace_id,
                )
                run_id = queued.run_id

            merged_params.setdefault("sdr_id", sdr_id)

        try:
            result = await asyncio.to_thread(
                _execute_internal_pipeline_sync,
                run_id,
                merged_params,
                db_url,
            )
        except Exception as exc:
            redacted = mask_pii(str(exc))
            log_error("Internal task execution failed (run_id=%s): %s", run_id, redacted)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Internal pipeline execution failed.",
            ) from exc

        return {
            "run_id": str(result.get("run_id") or run_id),
            "sdr_id": str(result.get("sdr_id") or sdr_id),
            "status": str(result.get("status") or PipelineRunStatus.COMPLETED.value),
            "briefing_mode": str(result.get("briefing_mode") or "mock"),
            "pending_approvals_count": len(result.get("pending_approval_ids") or []),
            "stage_counts": dict(result.get("stage_counts") or {}),
        }

    return application


app = create_app()


__all__ = [
    "BRIEFING_IFRAME_CSP",
    "CSRF_COOKIE_NAME",
    "CSRF_HEADER_NAME",
    "OAUTH_STATE_COOKIE_NAME",
    "PORTAL_CSP",
    "app",
    "create_app",
]


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(app, host=host, port=port)
