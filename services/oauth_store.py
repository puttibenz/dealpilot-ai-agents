"""
Encrypted Per-SDR OAuth Token Store & Google Web Authorization Code Flow Helpers.
Encrypts all OAuth tokens at rest using Fernet authenticated encryption (AES-128-CBC + HMAC-SHA256).
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from config import PROJECT_ROOT, get_settings
from db.models import OAuthTokenRecord, utcnow
from security.paths import validate_identifier
from utils.logging import log_warning

SUPPORTED_OAUTH_PROVIDERS = frozenset({"google_calendar", "google_gmail"})
_DEV_KEY_DERIVATION_INPUT = b"dealpilot-local-dev-oauth-fernet-fallback-v1"


def _derive_dev_fernet_key() -> bytes:
    digest = hashlib.sha256(_DEV_KEY_DERIVATION_INPUT).digest()
    return base64.urlsafe_b64encode(digest)


def _normalize_scopes(scopes: str | list[str] | tuple[str, ...] | set[str]) -> str:
    if isinstance(scopes, str):
        return " ".join(scopes.split())
    return " ".join(str(s).strip() for s in scopes if str(s).strip())


def _extract_expiry(token_dict: dict[str, Any]) -> datetime | None:
    raw_expiry = token_dict.get("expiry")
    if not isinstance(raw_expiry, str) or not raw_expiry.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw_expiry.replace("Z", "+00:00"))
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except ValueError:
        return None


class _ScopedOAuthTokenAdapter:
    """
    Adapter compatible with `tools.calendar_tools.get_google_credentials` and `_persist_token`.
    Supports `.load()`, `.save(token_json)`, and direct callable invocation `adapter(token_json)`.
    """

    def __init__(
        self,
        store: OAuthTokenStore,
        sdr_id: str,
        provider: str,
        *,
        default_scopes: str = "",
    ) -> None:
        self._store = store
        self._sdr_id = sdr_id
        self._provider = provider
        self._default_scopes = default_scopes

    def load(self) -> dict[str, Any] | None:
        return self._store.load_token(self._sdr_id, self._provider)

    def save(self, token_json: str | dict[str, Any]) -> None:
        token_dict = json.loads(token_json) if isinstance(token_json, str) else dict(token_json)
        scopes = token_dict.get("scopes") or self._default_scopes
        expires_at = _extract_expiry(token_dict)
        self._store.save_token(
            sdr_id=self._sdr_id,
            provider=self._provider,
            token_json=token_dict,
            scopes=scopes,
            expires_at=expires_at,
        )

    def __call__(self, token_json: str | dict[str, Any]) -> None:
        self.save(token_json)


def generate_pkce_code_verifier() -> str:
    """Generate an RFC 7636 PKCE code_verifier (86 URL-safe characters)."""
    return secrets.token_urlsafe(64)


def load_google_client_config(credentials_path: str | Path) -> dict[str, Any]:
    """Load and validate a Google OAuth 2.0 client_secret.json file."""
    raw = str(credentials_path or "").strip()
    if not raw:
        raise FileNotFoundError("GMAIL_CREDENTIALS_PATH is not configured.")
    path = Path(raw)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    if not path.is_file():
        raise FileNotFoundError(f"Google OAuth client secret not found at '{path}'.")
    parsed = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict) or not any(
        isinstance(parsed.get(section), dict) for section in ("web", "installed")
    ):
        raise ValueError(
            "Invalid Google OAuth client secret JSON: expected a top-level 'web' or 'installed' object."
        )
    return parsed


def build_google_auth_url(
    client_config: dict[str, Any],
    scopes: list[str],
    redirect_uri: str,
    state: str,
    *,
    code_verifier: str | None = None,
) -> str:
    """Construct a Google OAuth 2.0 Web Authorization Code (+ optional PKCE) consent URL."""
    if not state or not state.strip():
        raise ValueError("OAuth state parameter must not be empty.")
    if not redirect_uri or not redirect_uri.strip():
        raise ValueError("OAuth redirect_uri must not be empty.")

    from google_auth_oauthlib.flow import Flow

    flow_kwargs: dict[str, Any] = {
        "scopes": list(scopes),
        "redirect_uri": redirect_uri,
        "autogenerate_code_verifier": False,
    }
    if code_verifier:
        flow_kwargs["code_verifier"] = code_verifier

    flow = Flow.from_client_config(client_config, **flow_kwargs)
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="false",
        prompt="consent",
        state=state,
    )
    return str(auth_url)


def exchange_code_for_token(
    client_config: dict[str, Any],
    scopes: list[str],
    redirect_uri: str,
    code: str,
    *,
    code_verifier: str | None = None,
) -> dict[str, Any]:
    """Exchange a Google OAuth 2.0 authorization code (+ optional PKCE verifier) for credentials JSON."""
    if not code or not code.strip():
        raise ValueError("OAuth authorization code must not be empty.")

    from google_auth_oauthlib.flow import Flow

    flow_kwargs: dict[str, Any] = {
        "scopes": list(scopes),
        "redirect_uri": redirect_uri,
        "autogenerate_code_verifier": False,
    }
    if code_verifier:
        flow_kwargs["code_verifier"] = code_verifier

    flow = Flow.from_client_config(client_config, **flow_kwargs)
    flow.fetch_token(code=code)
    token_data = json.loads(flow.credentials.to_json())
    if not isinstance(token_data, dict):
        raise ValueError("Unexpected OAuth credential payload from Google.")
    return token_data


class OAuthTokenStore:
    """Fernet-encrypted database persistence layer for per-SDR OAuth tokens."""

    def __init__(
        self,
        session: Session,
        encryption_key: str = "",
        *,
        app_env: str | None = None,
    ) -> None:
        self._session = session
        resolved_env = (
            app_env.strip().lower()
            if isinstance(app_env, str) and app_env.strip()
            else get_settings().app_env
        )
        key_str = (encryption_key or "").strip()

        if not key_str:
            if resolved_env in {"staging", "prod"}:
                raise ValueError(
                    f"TOKEN_ENCRYPTION_KEY is required in '{resolved_env}' environment."
                )
            log_warning(
                "TOKEN_ENCRYPTION_KEY is unset in dev mode; using deterministic dev-only Fernet key."
            )
            key_bytes = _derive_dev_fernet_key()
        else:
            key_bytes = key_str.encode("ascii")

        try:
            self._fernet = Fernet(key_bytes)
        except Exception as exc:
            raise ValueError(
                "Invalid TOKEN_ENCRYPTION_KEY: expected a URL-safe base64-encoded 32-byte Fernet key."
            ) from exc

    @staticmethod
    def _validate_provider(provider: str) -> str:
        normalized = str(provider or "").strip().lower()
        if normalized not in SUPPORTED_OAUTH_PROVIDERS:
            raise ValueError(
                f"Unsupported OAuth provider '{provider}'; "
                f"expected one of {sorted(SUPPORTED_OAUTH_PROVIDERS)}."
            )
        return normalized

    def save_token(
        self,
        sdr_id: str,
        provider: str,
        token_json: str | dict[str, Any],
        scopes: str | list[str],
        expires_at: datetime | None = None,
    ) -> OAuthTokenRecord:
        """Encrypt and upsert an OAuth token record for `(sdr_id, provider)`."""
        clean_sdr_id = validate_identifier(sdr_id, field_name="sdr_id")
        clean_provider = self._validate_provider(provider)

        if isinstance(token_json, dict):
            serialized = json.dumps(token_json, ensure_ascii=False)
            resolved_expires = expires_at or _extract_expiry(token_json)
        elif isinstance(token_json, str):
            parsed = json.loads(token_json)
            if not isinstance(parsed, dict):
                raise ValueError("token_json must represent a JSON object.")
            serialized = json.dumps(parsed, ensure_ascii=False)
            resolved_expires = expires_at or _extract_expiry(parsed)
        else:
            raise TypeError("token_json must be a JSON string or dict.")

        encrypted_blob = self._fernet.encrypt(serialized.encode("utf-8")).decode("ascii")
        normalized_scopes = _normalize_scopes(scopes)
        now = utcnow()

        existing = self._session.scalar(
            select(OAuthTokenRecord).where(
                OAuthTokenRecord.sdr_id == clean_sdr_id,
                OAuthTokenRecord.provider == clean_provider,
            )
        )
        if existing is not None:
            existing.scopes = normalized_scopes
            existing.encrypted_token_blob = encrypted_blob
            existing.expires_at = resolved_expires
            existing.updated_at = now
            record = existing
        else:
            record = OAuthTokenRecord(
                sdr_id=clean_sdr_id,
                provider=clean_provider,
                scopes=normalized_scopes,
                encrypted_token_blob=encrypted_blob,
                expires_at=resolved_expires,
                updated_at=now,
            )
            self._session.add(record)

        self._session.flush()
        return record

    def load_token(self, sdr_id: str, provider: str) -> dict[str, Any] | None:
        """Load and decrypt a stored OAuth token for `(sdr_id, provider)`."""
        clean_sdr_id = validate_identifier(sdr_id, field_name="sdr_id")
        clean_provider = self._validate_provider(provider)

        record = self._session.scalar(
            select(OAuthTokenRecord).where(
                OAuthTokenRecord.sdr_id == clean_sdr_id,
                OAuthTokenRecord.provider == clean_provider,
            )
        )
        if record is None:
            return None

        try:
            plaintext = self._fernet.decrypt(record.encrypted_token_blob.encode("ascii")).decode(
                "utf-8"
            )
            parsed = json.loads(plaintext)
        except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
            log_warning(
                "Failed to decrypt OAuth token for sdr_id=%s provider=%s.",
                clean_sdr_id,
                clean_provider,
            )
            raise ValueError(
                "Unable to decrypt stored OAuth token (invalid key or corrupted token blob)."
            ) from exc

        if not isinstance(parsed, dict):
            raise ValueError("Decrypted OAuth token payload is not a JSON object.")
        return parsed

    def delete_token(self, sdr_id: str, provider: str) -> bool:
        """Delete a stored OAuth token for `(sdr_id, provider)` if present."""
        clean_sdr_id = validate_identifier(sdr_id, field_name="sdr_id")
        clean_provider = self._validate_provider(provider)
        record = self._session.scalar(
            select(OAuthTokenRecord).where(
                OAuthTokenRecord.sdr_id == clean_sdr_id,
                OAuthTokenRecord.provider == clean_provider,
            )
        )
        if record is None:
            return False
        self._session.delete(record)
        self._session.flush()
        return True

    def get_connection_status(self, sdr_id: str) -> dict[str, dict[str, Any]]:
        """Return non-secret connection metadata for all supported OAuth providers."""
        clean_sdr_id = validate_identifier(sdr_id, field_name="sdr_id")
        rows = self._session.scalars(
            select(OAuthTokenRecord).where(OAuthTokenRecord.sdr_id == clean_sdr_id)
        ).all()
        by_provider = {row.provider: row for row in rows}
        status_map: dict[str, dict[str, Any]] = {}
        for provider in sorted(SUPPORTED_OAUTH_PROVIDERS):
            rec = by_provider.get(provider)
            if rec is None:
                status_map[provider] = {
                    "connected": False,
                    "scopes": "",
                    "expires_at": None,
                    "updated_at": None,
                }
            else:
                status_map[provider] = {
                    "connected": True,
                    "scopes": rec.scopes,
                    "expires_at": rec.expires_at.isoformat() if rec.expires_at else None,
                    "updated_at": rec.updated_at.isoformat() if rec.updated_at else None,
                }
        return status_map

    def build_refresh_saver(
        self,
        sdr_id: str,
        provider: str,
        *,
        scopes: str | list[str] = "",
    ) -> _ScopedOAuthTokenAdapter:
        """
        Build a token adapter compatible with `tools.calendar_tools` and `tools.email_tools`
        for both loading per-SDR credentials and persisting refreshed OAuth tokens.
        """
        clean_sdr_id = validate_identifier(sdr_id, field_name="sdr_id")
        clean_provider = self._validate_provider(provider)
        return _ScopedOAuthTokenAdapter(
            self,
            clean_sdr_id,
            clean_provider,
            default_scopes=_normalize_scopes(scopes),
        )

    @staticmethod
    def build_google_auth_url(
        client_config: dict[str, Any],
        scopes: list[str],
        redirect_uri: str,
        state: str,
        *,
        code_verifier: str | None = None,
    ) -> str:
        """Construct a Google OAuth 2.0 Web Authorization Code (+ optional PKCE) consent URL."""
        return build_google_auth_url(
            client_config,
            scopes,
            redirect_uri,
            state,
            code_verifier=code_verifier,
        )

    @staticmethod
    def exchange_code_for_token(
        client_config: dict[str, Any],
        scopes: list[str],
        redirect_uri: str,
        code: str,
        *,
        code_verifier: str | None = None,
    ) -> dict[str, Any]:
        """Exchange a Google OAuth 2.0 authorization code (+ optional PKCE verifier) for credentials JSON."""
        return exchange_code_for_token(
            client_config,
            scopes,
            redirect_uri,
            code,
            code_verifier=code_verifier,
        )


__all__ = [
    "OAuthTokenStore",
    "SUPPORTED_OAUTH_PROVIDERS",
    "build_google_auth_url",
    "exchange_code_for_token",
    "generate_pkce_code_verifier",
    "load_google_client_config",
]
