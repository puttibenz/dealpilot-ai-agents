"""
Authentication, Authorization, CSRF Protection, Internal OIDC Task Verification,
and Sliding-Window Rate Limiting for DealPilot FastAPI Endpoints.
"""

from __future__ import annotations

import hmac
import math
import os
import threading
import time
from collections import deque
from typing import Any, Literal

from fastapi import HTTPException, Request, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from config import Settings, get_settings
from db.models import SDRUser
from db.session import session_scope
from utils.logging import log_warning

SESSION_COOKIE_NAME = "dealpilot_session"
IAP_JWT_HEADER = "X-Goog-IAP-JWT-Assertion"
DEV_USER_EMAIL_HEADER = "X-Dev-User-Email"
INTERNAL_TASK_TOKEN_HEADER = "X-DealPilot-Internal-Token"  # noqa: S105  # nosec B105

_IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key-jwk"
_IAP_ISSUER = "https://cloud.google.com/iap"
_SESSION_SALT = "dealpilot-session-v1"
_CSRF_SALT = "dealpilot-csrf-v1"


class AuthUser(BaseModel):
    """Authenticated DealPilot user principal."""

    email: str
    sdr_id: str
    name: str
    role: Literal["sdr", "admin"] = "sdr"


def verify_iap_jwt(token: str, audience: str) -> dict[str, Any]:
    """
    Verify a Google Cloud Identity-Aware Proxy (IAP) JWT assertion using Google's
    public JWK certs and strict audience + issuer validation.
    """
    raw_token = (token or "").strip()
    raw_audience = (audience or "").strip()
    if not raw_token:
        raise ValueError("IAP JWT token must not be empty.")
    if not raw_audience:
        raise ValueError("IAP audience must be configured to verify IAP JWTs.")

    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2 import id_token

    claims = id_token.verify_token(
        raw_token,
        GoogleAuthRequest(),
        audience=raw_audience,
        certs_url=_IAP_CERTS_URL,
    )
    claims_dict = dict(claims)
    issuer = str(claims_dict.get("iss") or "")
    if issuer != _IAP_ISSUER:
        raise ValueError(f"Invalid IAP JWT issuer: '{issuer}'.")
    return claims_dict


def verify_oidc_bearer(token: str, audience: str | None = None) -> dict[str, Any]:
    """Verify a Google-signed OIDC ID token (e.g., Cloud Tasks / Cloud Scheduler / IAM)."""
    raw_token = (token or "").strip()
    if not raw_token:
        raise ValueError("OIDC bearer token must not be empty.")

    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2 import id_token

    claims = id_token.verify_oauth2_token(
        raw_token,
        GoogleAuthRequest(),
        audience=audience.strip() if isinstance(audience, str) and audience.strip() else None,
    )
    return dict(claims)


def create_session_cookie(user: AuthUser, secret: str) -> str:
    """Create a signed, timestamped session cookie value for `user`."""
    clean_secret = (secret or "").strip()
    if not clean_secret:
        raise ValueError("Session secret must not be empty.")
    serializer = URLSafeTimedSerializer(clean_secret, salt=_SESSION_SALT)
    return str(serializer.dumps(user.model_dump(mode="json")))


def parse_session_cookie(cookie: str, secret: str, max_age: int = 86400) -> AuthUser | None:
    """Verify and parse a signed session cookie; returns `None` if invalid or expired."""
    if not cookie or not secret:
        return None
    serializer = URLSafeTimedSerializer(secret.strip(), salt=_SESSION_SALT)
    try:
        payload = serializer.loads(cookie, max_age=max_age)
        return AuthUser.model_validate(payload)
    except (BadSignature, SignatureExpired, ValidationError, TypeError, ValueError):
        return None


def generate_csrf_token(session_id: str, secret: str) -> str:
    """Generate a signed CSRF token bound to `session_id`."""
    if not session_id or not session_id.strip():
        raise ValueError("session_id must not be empty.")
    if not secret or not secret.strip():
        raise ValueError("CSRF secret must not be empty.")
    serializer = URLSafeTimedSerializer(secret.strip(), salt=_CSRF_SALT)
    return str(serializer.dumps({"sid": session_id.strip()}))


def verify_csrf_token(token: str, session_id: str, secret: str, *, max_age: int = 86400) -> bool:
    """Verify a signed CSRF token against the expected `session_id` in constant time."""
    if not token or not session_id or not secret:
        return False
    serializer = URLSafeTimedSerializer(secret.strip(), salt=_CSRF_SALT)
    try:
        payload = serializer.loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    expected = session_id.strip()
    actual = str(payload.get("sid") or "")
    return bool(actual) and hmac.compare_digest(actual, expected)


def _extract_bearer_token(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization", "").strip()
    if not auth_header:
        return None
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _resolve_request_settings(request: Request) -> Settings:
    app = request.scope.get("app")
    if app is not None:
        state_settings = getattr(getattr(app, "state", None), "settings", None)
        if isinstance(state_settings, Settings):
            return state_settings
    return get_settings()


def _resolve_request_db_context(
    request: Request,
) -> tuple[Session | None, str | None]:
    req_session = getattr(request.state, "db", None)
    if isinstance(req_session, Session):
        return req_session, None
    app = request.scope.get("app")
    db_url = getattr(getattr(app, "state", None), "database_url", None) if app is not None else None
    return None, (str(db_url) if db_url else None)


def _lookup_active_sdr_by_email(
    email: str,
    *,
    session: Session | None = None,
    database_url: str | None = None,
) -> AuthUser | None:
    normalized = (email or "").strip().lower()
    if not normalized:
        return None

    def _query(s: Session) -> AuthUser | None:
        record = s.scalar(
            select(SDRUser).where(
                func.lower(SDRUser.email) == normalized,
                SDRUser.is_active.is_(True),
            )
        )
        if record is None:
            return None
        role: Literal["sdr", "admin"] = (
            "admin" if str(record.role).strip().lower() == "admin" else "sdr"
        )
        return AuthUser(
            email=record.email,
            sdr_id=record.sdr_id,
            name=record.name,
            role=role,
        )

    if session is not None:
        return _query(session)
    with session_scope(database_url) as scoped:
        return _query(scoped)


def get_current_user(request: Request) -> AuthUser:
    """
    FastAPI dependency resolving the authenticated `AuthUser`.

    - In `staging` / `prod`: requires a verified Google IAP JWT (`X-Goog-IAP-JWT-Assertion`)
      or a verified OIDC `Authorization: Bearer` token mapped to an active `SDRUser`.
    - In `dev`: accepts a signed session cookie (`dealpilot_session`), verified IAP/OIDC
      token, or `X-Dev-User-Email` header mapped against `SDRUser`.
    - Raises HTTP 401 if unauthenticated or HTTP 403 if the authenticated identity is not
      an active DealPilot user.
    """
    settings = _resolve_request_settings(request)
    db_session, db_url = _resolve_request_db_context(request)

    iap_jwt = request.headers.get(IAP_JWT_HEADER, "").strip()
    bearer_token = _extract_bearer_token(request)

    if iap_jwt:
        try:
            claims = verify_iap_jwt(iap_jwt, audience=settings.iap_audience)
        except Exception as exc:
            log_warning("IAP JWT verification failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid IAP JWT assertion.",
            ) from exc
        email = str(claims.get("email") or "").strip().lower()
        user = _lookup_active_sdr_by_email(email, session=db_session, database_url=db_url)
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Authenticated user is not registered as an active SDR.",
            )
        return user

    if bearer_token:
        try:
            claims = verify_oidc_bearer(bearer_token, audience=settings.iap_audience or None)
        except Exception as exc:
            log_warning("OIDC Bearer token verification failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid OIDC bearer token.",
            ) from exc
        email = str(claims.get("email") or "").strip().lower()
        user = _lookup_active_sdr_by_email(email, session=db_session, database_url=db_url)
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Authenticated user is not registered as an active SDR.",
            )
        return user

    if settings.app_env in {"staging", "prod"}:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required (IAP JWT or OIDC Bearer token).",
        )

    # Local dev mode: signed session cookie or X-Dev-User-Email mapped to SDRUser
    raw_cookie = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
    if raw_cookie:
        cookie_user = parse_session_cookie(raw_cookie, settings.session_secret_key_value)
        if cookie_user is not None:
            return cookie_user

    dev_email = request.headers.get(DEV_USER_EMAIL_HEADER, "").strip()
    if dev_email:
        user = _lookup_active_sdr_by_email(dev_email, session=db_session, database_url=db_url)
        if user is not None:
            return user
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unknown or inactive dev user email.",
        )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required.",
    )


def require_sdr_access(user: AuthUser, target_sdr_id: str) -> None:
    """Enforce tenant/SDR isolation unless the caller holds the `admin` role."""
    if user.role == "admin":
        return
    if user.sdr_id != target_sdr_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access denied to SDR resource '{target_sdr_id}'.",
        )


def verify_internal_task_oidc(request: Request) -> dict[str, Any]:
    """
    Verify internal Cloud Tasks / Cloud Scheduler OIDC Bearer tokens in `staging`/`prod`.
    In `dev`, allows either a verified OIDC Bearer token or a matching local shared header
    (`X-DealPilot-Internal-Token`).
    """
    settings = _resolve_request_settings(request)
    bearer_token = _extract_bearer_token(request)

    if settings.app_env in {"staging", "prod"}:
        if not bearer_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing internal task OIDC Bearer token.",
            )
        try:
            claims = verify_oidc_bearer(
                bearer_token,
                audience=settings.cloud_tasks_target_url or None,
            )
        except Exception as exc:
            log_warning("Internal task OIDC verification failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid internal task OIDC token.",
            ) from exc

        expected_sa = settings.cloud_tasks_service_account.strip().lower()
        if expected_sa:
            token_email = str(claims.get("email") or "").strip().lower()
            if not token_email or not hmac.compare_digest(token_email, expected_sa):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="OIDC token service account is not authorized for internal tasks.",
                )
        return claims

    if bearer_token:
        try:
            return verify_oidc_bearer(
                bearer_token,
                audience=settings.cloud_tasks_target_url or None,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid OIDC bearer token.",
            ) from exc

    provided_secret = request.headers.get(INTERNAL_TASK_TOKEN_HEADER, "").strip()
    expected_secret = (
        os.getenv("INTERNAL_TASK_TOKEN", "").strip() or settings.session_secret_key_value
    )
    if (
        provided_secret
        and expected_secret
        and hmac.compare_digest(provided_secret, expected_secret)
    ):
        return {
            "sub": "dev-internal-task",
            "email": "dev-internal@local",
            "mode": "dev",
        }

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Internal task authentication required.",
    )


class SlidingWindowRateLimiter:
    """Thread-safe per-subject sliding-window rate limiter raising HTTP 429 on breach."""

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        if max_requests < 1:
            raise ValueError("max_requests must be >= 1.")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be > 0.")
        self.max_requests = int(max_requests)
        self.window_seconds = float(window_seconds)
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def check(self, key: str) -> None:
        """Record a request for `key` or raise HTTP 429 if the window limit is exceeded."""
        subject = str(key or "anonymous")
        now = time.monotonic()
        cutoff = now - self.window_seconds

        with self._lock:
            bucket = self._buckets.get(subject)
            if bucket is None:
                bucket = deque()
                self._buckets[subject] = bucket

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self.max_requests:
                retry_after = max(1, math.ceil(self.window_seconds - (now - bucket[0])))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded. Please try again later.",
                    headers={"Retry-After": str(retry_after)},
                )

            bucket.append(now)

    def __call__(self, key: str) -> None:
        self.check(key)

    def reset(self, key: str | None = None) -> None:
        """Reset rate-limit state for one key or all keys."""
        with self._lock:
            if key is None:
                self._buckets.clear()
            else:
                self._buckets.pop(key, None)


__all__ = [
    "AuthUser",
    "DEV_USER_EMAIL_HEADER",
    "IAP_JWT_HEADER",
    "INTERNAL_TASK_TOKEN_HEADER",
    "SESSION_COOKIE_NAME",
    "SlidingWindowRateLimiter",
    "create_session_cookie",
    "generate_csrf_token",
    "get_current_user",
    "parse_session_cookie",
    "require_sdr_access",
    "verify_csrf_token",
    "verify_iap_jwt",
    "verify_internal_task_oidc",
    "verify_oidc_bearer",
]
