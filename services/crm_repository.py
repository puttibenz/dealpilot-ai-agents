"""
CRM Repository Abstraction — CSV, PostgreSQL/SQLite, and HubSpot v3 API adapters.
Enforces strict validation, opt-out & suppression filtering, sanitization,
and activity write-back.
"""

from __future__ import annotations

import csv
import io
import json
import math
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

import httpx
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from config import PROJECT_ROOT, Settings, get_settings
from db.models import AuditEvent, LeadRecord, SuppressionEntry, utcnow
from db.session import session_scope
from models.schemas import DealStage, IntegrationError, Lead
from security.policies import (
    sanitize_csv_cell,
    sanitize_untrusted_text,
    validate_email_address,
)
from tools.crm_tools import fetch_leads_from_csv
from utils.logging import log_info, log_warning, mask_pii

_T = TypeVar("_T")
_VALID_DEAL_STAGES = frozenset(stage.value for stage in DealStage)
_TRUTHY_VALUES = frozenset({"1", "true", "yes", "y", "on"})
_CLOSED_HUBSPOT_STAGES = frozenset({"closedwon", "closedlost", "closed_won", "closed_lost"})


@runtime_checkable
class CRMRepository(Protocol):
    """Canonical CRM data access contract for DealPilot."""

    def fetch_leads(
        self,
        *,
        limit: int | None = None,
        include_suppressed: bool = False,
    ) -> list[Lead]: ...

    def upsert_leads(self, leads: list[Lead]) -> int: ...

    def log_activity(self, lead_id: str, activity_type: str, summary: str) -> bool: ...


def _sanitize_text(value: Any, *, apply_csv_guard: bool = True) -> str:
    raw = "" if value is None else str(value)
    cleaned = sanitize_untrusted_text(raw, enabled=True)
    if apply_csv_guard:
        cleaned = sanitize_csv_cell(cleaned)
    return cleaned


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in _TRUTHY_VALUES


def _parse_finite_deal_value(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError("deal_value is missing or invalid.")
    if isinstance(value, (int, float)):
        parsed = float(value)
    else:
        cleaned = str(value).strip().replace("$", "").replace(",", "")
        if not cleaned:
            raise ValueError("deal_value is empty.")
        parsed = float(cleaned)
    if math.isnan(parsed) or math.isinf(parsed) or parsed < 0.0:
        raise ValueError(f"deal_value must be a finite non-negative number (got {value!r}).")
    return parsed


def _parse_iso_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.astimezone(UTC).date() if value.tzinfo else value.date()
    if isinstance(value, date) and not isinstance(value, bool):
        return value
    if not isinstance(value, str) or not value.strip():
        raise ValueError("last_contact_date is empty.")
    raw = value.strip()
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        return datetime.strptime(raw, "%Y-%m-%d").date()
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt.astimezone(UTC).date() if dt.tzinfo else dt.date()


def _record_to_lead(record: LeadRecord) -> Lead:
    stage = record.deal_stage.strip().lower()
    if stage not in _VALID_DEAL_STAGES:
        stage = DealStage.PROSPECTING.value
    return Lead(
        id=record.id,
        external_id=record.external_id,
        crm_source=record.crm_source or "postgres",
        name=record.name,
        company=record.company,
        email=record.email,
        deal_value=float(record.deal_value),
        deal_stage=stage,  # type: ignore[arg-type]
        last_contact_date=_parse_iso_date(record.last_contact_date),
        do_not_contact=bool(record.do_not_contact),
        timezone=record.timezone or "UTC",
        locale=record.locale or "en",
        notes=record.notes,
    )


def _fetch_suppressed_emails(session: Session) -> set[str]:
    rows = session.scalars(select(SuppressionEntry.email)).all()
    return {email.strip().lower() for email in rows if email and email.strip()}


class CSVCRMRepository:
    """CRM repository backed by a local CSV file with optional DB suppression filtering."""

    def __init__(
        self,
        csv_path: str | Path,
        *,
        allowed_dir: Path | None = None,
        session: Session | None = None,
    ) -> None:
        self._csv_path = Path(csv_path)
        self._allowed_dir = allowed_dir
        self._session = session

    def fetch_leads(
        self,
        *,
        limit: int | None = None,
        include_suppressed: bool = False,
    ) -> list[Lead]:
        suppressed: set[str] | None = None
        if not include_suppressed and self._session is not None:
            suppressed = _fetch_suppressed_emails(self._session)

        leads = fetch_leads_from_csv(
            self._csv_path,
            allowed_dir=self._allowed_dir,
            suppressed_emails=suppressed,
        )
        if limit is not None:
            if limit < 0:
                raise ValueError("limit must be non-negative.")
            return leads[:limit]
        return leads

    def upsert_leads(self, leads: list[Lead]) -> int:
        raise NotImplementedError(
            "CSVCRMRepository is read-only; use PostgresCRMRepository to persist leads."
        )

    def log_activity(self, lead_id: str, activity_type: str, summary: str) -> bool:
        if self._session is not None:
            event = AuditEvent(
                actor="system",
                sdr_id="system",
                action=f"crm_activity:{activity_type}",
                resource_type="lead",
                resource_id=lead_id,
                metadata_json=json.dumps(
                    {
                        "source": "csv",
                        "activity_type": activity_type,
                        "summary": mask_pii(summary),
                    },
                    ensure_ascii=False,
                ),
            )
            self._session.add(event)
            self._session.flush()
            return True
        log_info(
            "CSVCRMRepository activity noted (lead_id=%s, type=%s).",
            lead_id,
            activity_type,
        )
        return False


class PostgresCRMRepository:
    """CRM repository backed by SQLAlchemy (PostgreSQL in prod/staging, SQLite locally)."""

    def __init__(self, session: Session | None = None) -> None:
        self._session = session

    def _run_with_session(self, fn: Callable[[Session], _T]) -> _T:
        if self._session is not None:
            return fn(self._session)
        with session_scope() as scoped:
            return fn(scoped)

    def fetch_leads(
        self,
        *,
        limit: int | None = None,
        include_suppressed: bool = False,
    ) -> list[Lead]:
        if limit is not None and limit < 0:
            raise ValueError("limit must be non-negative.")

        def _query(session: Session) -> list[Lead]:
            stmt = select(LeadRecord)
            if not include_suppressed:
                suppressed_subq = select(func.lower(SuppressionEntry.email))
                stmt = stmt.where(
                    LeadRecord.do_not_contact.is_(False),
                    ~func.lower(LeadRecord.email).in_(suppressed_subq),
                )
            stmt = stmt.order_by(LeadRecord.updated_at.desc(), LeadRecord.id.asc())
            if limit is not None:
                stmt = stmt.limit(limit)

            records = session.scalars(stmt).all()
            return [_record_to_lead(rec) for rec in records]

        return self._run_with_session(_query)

    def upsert_leads(self, leads: list[Lead]) -> int:
        if not leads:
            return 0

        def _upsert(session: Session) -> int:
            now = utcnow()
            count = 0
            for lead in leads:
                clean_name = _sanitize_text(lead.name)
                clean_company = _sanitize_text(lead.company)
                clean_email = validate_email_address(str(lead.email)).lower()
                clean_notes = _sanitize_text(lead.notes) if lead.notes is not None else None
                date_str = lead.last_contact_date.strftime("%Y-%m-%d")

                existing = session.get(LeadRecord, lead.id)
                if existing is not None:
                    existing.external_id = lead.external_id
                    existing.crm_source = lead.crm_source or existing.crm_source
                    existing.name = clean_name
                    existing.company = clean_company
                    existing.email = clean_email
                    existing.deal_value = float(lead.deal_value)
                    existing.deal_stage = str(lead.deal_stage).lower()
                    existing.last_contact_date = date_str
                    existing.do_not_contact = bool(lead.do_not_contact)
                    existing.timezone = lead.timezone or "UTC"
                    existing.locale = lead.locale or "en"
                    existing.notes = clean_notes or None
                    existing.updated_at = now
                else:
                    session.add(
                        LeadRecord(
                            id=lead.id,
                            external_id=lead.external_id,
                            crm_source=lead.crm_source or "postgres",
                            name=clean_name,
                            company=clean_company,
                            email=clean_email,
                            deal_value=float(lead.deal_value),
                            deal_stage=str(lead.deal_stage).lower(),
                            last_contact_date=date_str,
                            do_not_contact=bool(lead.do_not_contact),
                            timezone=lead.timezone or "UTC",
                            locale=lead.locale or "en",
                            notes=clean_notes or None,
                            updated_at=now,
                        )
                    )
                count += 1
            session.flush()
            return count

        return self._run_with_session(_upsert)

    def import_csv_bytes(self, content: bytes, *, strict: bool = False) -> tuple[int, list[str]]:
        """
        Validate and import leads from raw CSV bytes into the database.
        Returns `(imported_count, warnings)`.
        """
        try:
            decoded = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError(f"CSV content must be valid UTF-8: {exc}") from exc

        reader = csv.DictReader(io.StringIO(decoded))
        required_cols = {
            "id",
            "name",
            "company",
            "email",
            "deal_value",
            "deal_stage",
            "last_contact_date",
        }
        fieldnames = {f.strip() for f in (reader.fieldnames or []) if f}
        missing_cols = sorted(required_cols - fieldnames)
        if missing_cols:
            msg = f"Missing required CSV columns: {', '.join(missing_cols)}"
            if strict:
                raise ValueError(msg)
            return (0, [msg])

        valid_leads: list[Lead] = []
        warnings: list[str] = []

        for row_num, row in enumerate(reader, start=2):
            try:
                if row is None:
                    raise ValueError("Empty CSV row.")
                lead_id = _sanitize_text(row.get("id", "")).strip()
                name = _sanitize_text(row.get("name", ""))
                company = _sanitize_text(row.get("company", ""))
                email = validate_email_address(
                    _sanitize_text(row.get("email", ""), apply_csv_guard=False).strip()
                )
                deal_value = _parse_finite_deal_value(row.get("deal_value"))
                deal_stage = _sanitize_text(row.get("deal_stage", "")).strip().lower()
                if deal_stage not in _VALID_DEAL_STAGES:
                    raise ValueError(f"Unsupported deal_stage '{deal_stage}'.")
                last_contact_date = _parse_iso_date(row.get("last_contact_date"))
                do_not_contact = _parse_bool(row.get("do_not_contact", False))
                notes = _sanitize_text(row.get("notes", ""))
                timezone = _sanitize_text(row.get("timezone", "")).strip() or "UTC"
                locale = _sanitize_text(row.get("locale", "")).strip() or "en"
                external_id = _sanitize_text(row.get("external_id", "")).strip() or None
                crm_source = _sanitize_text(row.get("crm_source", "")).strip() or "csv"

                lead = Lead(
                    id=lead_id,
                    external_id=external_id,
                    crm_source=crm_source,
                    name=name,
                    company=company,
                    email=email,
                    deal_value=deal_value,
                    deal_stage=deal_stage,  # type: ignore[arg-type]
                    last_contact_date=last_contact_date,
                    do_not_contact=do_not_contact,
                    timezone=timezone,
                    locale=locale,
                    notes=notes or None,
                )
                valid_leads.append(lead)
            except (ValueError, KeyError, TypeError, ValidationError) as exc:
                msg = f"Row {row_num}: {exc}"
                if strict:
                    raise ValueError(f"Invalid CSV import row ({msg})") from exc
                warnings.append(msg)

        imported_count = self.upsert_leads(valid_leads) if valid_leads else 0
        return (imported_count, warnings)

    def log_activity(self, lead_id: str, activity_type: str, summary: str) -> bool:
        def _log(session: Session) -> bool:
            record = session.get(LeadRecord, lead_id)
            if record is None:
                return False
            now = utcnow()
            record.last_contact_date = now.date().strftime("%Y-%m-%d")
            record.updated_at = now
            session.add(
                AuditEvent(
                    actor="system",
                    sdr_id="system",
                    action=f"crm_activity:{activity_type}",
                    resource_type="lead",
                    resource_id=lead_id,
                    metadata_json=json.dumps(
                        {
                            "activity_type": activity_type,
                            "summary": mask_pii(summary),
                        },
                        ensure_ascii=False,
                    ),
                )
            )
            session.flush()
            return True

        return self._run_with_session(_log)


def _is_retryable_httpx_error(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status == 429 or status >= 500
    return False


def _map_hubspot_stage(
    raw_stage: str | None,
) -> Literal["prospecting", "qualified", "proposal", "negotiation"] | None:
    if not raw_stage:
        return "prospecting"
    normalized = raw_stage.strip().lower().replace(" ", "").replace("-", "")
    if normalized in _CLOSED_HUBSPOT_STAGES:
        return None
    if normalized in {
        "contractsent",
        "decisionmakerboughtin",
        "negotiation",
        "closing",
    }:
        return "negotiation"
    if normalized in {
        "presentationscheduled",
        "proposal",
        "proposalsent",
    }:
        return "proposal"
    if normalized in {
        "qualifiedtobuy",
        "qualified",
        "discovery",
    }:
        return "qualified"
    return "prospecting"


class HubSpotCRMRepository:
    """CRM repository integrating with HubSpot CRM v3 REST API."""

    def __init__(
        self,
        access_token: str,
        *,
        base_url: str = "https://api.hubapi.com",
        timeout: float = 10.0,
        client: httpx.Client | None = None,
    ) -> None:
        token = (access_token or "").strip()
        if not token:
            raise ValueError("HubSpot access_token must not be empty.")
        self._access_token = token
        self._base_url = base_url.rstrip("/")
        self._timeout = float(timeout)
        self._injected_client = client

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _request_json(
        self,
        client: httpx.Client,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"

        @retry(
            retry=retry_if_exception(_is_retryable_httpx_error),
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=0.5, min=0.2, max=4.0),
            reraise=True,
        )
        def _send() -> dict[str, Any]:
            response = client.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
                timeout=self._timeout,
            )
            response.raise_for_status()
            if not response.content:
                return {}
            parsed = response.json()
            return parsed if isinstance(parsed, dict) else {}

        try:
            return _send()
        except httpx.HTTPError as exc:
            raise IntegrationError(f"HubSpot API {method} {path} failed: {exc}") from exc

    def _fetch_contact(
        self,
        client: httpx.Client,
        contact_id: str,
        cache: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        if contact_id in cache:
            return cache[contact_id]
        data = self._request_json(
            client,
            "GET",
            f"/crm/v3/objects/contacts/{contact_id}",
            params={
                "properties": (
                    "firstname,lastname,email,company,hs_email_optout,hs_timezone,hs_language"
                )
            },
        )
        cache[contact_id] = data
        return data

    def fetch_leads(
        self,
        *,
        limit: int | None = None,
        include_suppressed: bool = False,
    ) -> list[Lead]:
        if limit is not None and limit < 0:
            raise ValueError("limit must be non-negative.")
        if limit == 0:
            return []

        owns_client = self._injected_client is None
        client = (
            self._injected_client
            if self._injected_client is not None
            else httpx.Client(timeout=self._timeout)
        )
        leads: list[Lead] = []
        contact_cache: dict[str, dict[str, Any]] = {}
        after: str | None = None

        try:
            while True:
                page_limit = 100
                if limit is not None:
                    remaining = limit - len(leads)
                    if remaining <= 0:
                        break
                    page_limit = min(100, max(1, remaining))

                params: dict[str, Any] = {
                    "limit": page_limit,
                    "properties": (
                        "dealname,amount,dealstage,notes_last_updated,hs_lastmodifieddate,closedate"
                    ),
                    "associations": "contacts",
                }
                if after:
                    params["after"] = after

                page = self._request_json(client, "GET", "/crm/v3/objects/deals", params=params)
                deals = page.get("results") or []
                for deal in deals:
                    if limit is not None and len(leads) >= limit:
                        break
                    lead = self._convert_deal_to_lead(
                        client,
                        deal,
                        contact_cache=contact_cache,
                        include_suppressed=include_suppressed,
                    )
                    if lead is not None:
                        leads.append(lead)

                paging = page.get("paging") or {}
                next_info = paging.get("next") if isinstance(paging, dict) else None
                next_after = next_info.get("after") if isinstance(next_info, dict) else None
                if not next_after or (limit is not None and len(leads) >= limit):
                    break
                after = str(next_after)
        finally:
            if owns_client:
                client.close()

        return leads

    def _convert_deal_to_lead(
        self,
        client: httpx.Client,
        deal: dict[str, Any],
        *,
        contact_cache: dict[str, dict[str, Any]],
        include_suppressed: bool,
    ) -> Lead | None:
        deal_id = str(deal.get("id") or "").strip()
        props = deal.get("properties") or {}
        mapped_stage = _map_hubspot_stage(props.get("dealstage"))
        if mapped_stage is None:
            return None

        assoc_contacts = deal.get("associations", {}).get("contacts", {}).get("results", [])
        if not assoc_contacts:
            return None

        contact_id = str(assoc_contacts[0].get("id") or "").strip()
        if not contact_id:
            return None

        contact = self._fetch_contact(client, contact_id, contact_cache)
        c_props = contact.get("properties") or {}

        do_not_contact = _parse_bool(c_props.get("hs_email_optout", False))
        if do_not_contact and not include_suppressed:
            return None

        raw_email = str(c_props.get("email") or "").strip()
        if not raw_email:
            return None
        try:
            email = validate_email_address(raw_email)
        except Exception as exc:
            log_warning("Skipping HubSpot deal %s with invalid email: %s", deal_id, exc)
            return None

        first = str(c_props.get("firstname") or "").strip()
        last = str(c_props.get("lastname") or "").strip()
        full_name = _sanitize_text(f"{first} {last}".strip() or email.split("@")[0])
        company = _sanitize_text(
            c_props.get("company") or props.get("dealname") or "Unknown Company"
        )
        raw_amount = props.get("amount")
        try:
            deal_value = (
                _parse_finite_deal_value(raw_amount) if raw_amount not in (None, "") else 0.0
            )
        except ValueError:
            deal_value = 0.0

        raw_date = (
            props.get("notes_last_updated")
            or props.get("hs_lastmodifieddate")
            or props.get("closedate")
        )
        try:
            last_contact = _parse_iso_date(raw_date) if raw_date else datetime.now(UTC).date()
        except ValueError:
            last_contact = datetime.now(UTC).date()

        notes = _sanitize_text(props.get("dealname") or "") or None
        timezone = _sanitize_text(c_props.get("hs_timezone") or "").strip() or "UTC"
        locale = _sanitize_text(c_props.get("hs_language") or "").strip() or "en"

        try:
            return Lead(
                id=f"hs_deal_{deal_id}",
                external_id=deal_id,
                crm_source="hubspot",
                name=full_name,
                company=company,
                email=email,
                deal_value=deal_value,
                deal_stage=mapped_stage,
                last_contact_date=last_contact,
                do_not_contact=do_not_contact,
                timezone=timezone,
                locale=locale,
                notes=notes,
            )
        except ValidationError as exc:
            log_warning("Skipping invalid HubSpot deal %s: %s", deal_id, exc)
            return None

    def upsert_leads(self, leads: list[Lead]) -> int:
        raise NotImplementedError(
            "HubSpotCRMRepository.upsert_leads is not supported; manage deals via HubSpot."
        )

    def log_activity(self, lead_id: str, activity_type: str, summary: str) -> bool:
        owns_client = self._injected_client is None
        client = (
            self._injected_client
            if self._injected_client is not None
            else httpx.Client(timeout=self._timeout)
        )
        payload: dict[str, Any] = {
            "properties": {
                "hs_timestamp": utcnow().isoformat(),
                "hs_note_body": f"[{activity_type}] (lead={lead_id}) {summary}",
            }
        }
        try:
            self._request_json(client, "POST", "/crm/v3/objects/notes", json_body=payload)
            return True
        finally:
            if owns_client:
                client.close()


def get_crm_repository(
    settings: Settings | None = None,
    *,
    session: Session | None = None,
    csv_path: str | Path | None = None,
    allowed_dir: Path | None = None,
) -> CRMRepository:
    """Resolve the active CRMRepository implementation from settings or explicit override."""
    resolved_settings = settings or get_settings()

    if csv_path is not None:
        return CSVCRMRepository(
            csv_path,
            allowed_dir=allowed_dir,
            session=session,
        )

    backend = resolved_settings.crm_backend
    if backend == "csv":
        return CSVCRMRepository(
            resolved_settings.crm_csv_path,
            allowed_dir=allowed_dir or (PROJECT_ROOT / "data"),
            session=session,
        )
    if backend == "hubspot":
        token = resolved_settings.hubspot_access_token_value
        if not token:
            raise IntegrationError(
                "HUBSPOT_ACCESS_TOKEN must be configured when CRM_BACKEND='hubspot'."
            )
        return HubSpotCRMRepository(token)
    return PostgresCRMRepository(session=session)


__all__ = [
    "CRMRepository",
    "CSVCRMRepository",
    "HubSpotCRMRepository",
    "PostgresCRMRepository",
    "get_crm_repository",
]
