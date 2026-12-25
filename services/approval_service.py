"""
Human-in-the-Loop (HITL) Outbound Approval Service, Idempotency Ledger,
Suppression Management, and Audit Trail.

Prospect emails and follow-up calendar schedules are NEVER executed directly
from an LLM tool; they are queued here as `OutboundApproval` records and executed
only upon explicit human approval with kill-switch, suppression, and idempotency guards.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from config import Settings, get_settings
from db.models import (
    AuditEvent,
    IdempotencyKey,
    LeadRecord,
    OAuthTokenRecord,
    OutboundApproval,
    SuppressionEntry,
    utcnow,
)
from models.schemas import (
    ApprovalActionType,
    ApprovalStatus,
    BriefingItem,
)
from security.policies import (
    PolicyViolationError,
    assert_outbound_enabled,
    validate_email_address,
    validate_no_crlf,
)
from services.crm_repository import HubSpotCRMRepository, PostgresCRMRepository
from services.oauth_store import OAuthTokenStore
from tools.calendar_tools import CALENDAR_SCOPES, GMAIL_SCOPES, create_followup_schedule
from tools.email_tools import send_email_via_gmail
from utils.logging import log_warning, mask_pii

_APPROVAL_IDEMPOTENCY_SCOPE = "outbound_approval"


def record_audit_event(
    session: Session,
    *,
    actor: str,
    sdr_id: str,
    action: str,
    resource_type: str,
    resource_id: str,
    metadata: dict[str, Any] | None = None,
) -> AuditEvent:
    """Persist an immutable compliance audit event."""
    event = AuditEvent(
        actor=str(actor or "system"),
        sdr_id=str(sdr_id or "system"),
        action=str(action),
        resource_type=str(resource_type),
        resource_id=str(resource_id),
        metadata_json=json.dumps(metadata or {}, ensure_ascii=False, default=str),
    )
    session.add(event)
    session.flush()
    return event


def check_idempotency(session: Session, key: str, scope: str) -> dict[str, Any] | None:
    """Look up a previously recorded idempotent execution response."""
    row = session.scalar(
        select(IdempotencyKey).where(
            IdempotencyKey.key == key,
            IdempotencyKey.scope == scope,
        )
    )
    if row is None:
        return None
    parsed = json.loads(row.response_json)
    return parsed if isinstance(parsed, dict) else {"result": parsed}


def save_idempotency(session: Session, key: str, scope: str, response: dict[str, Any]) -> None:
    """Persist an idempotency response ledger entry."""
    serialized = json.dumps(response, ensure_ascii=False, default=str)
    existing = session.get(IdempotencyKey, key)
    if existing is not None:
        existing.scope = scope
        existing.response_json = serialized
    else:
        session.add(
            IdempotencyKey(
                key=key,
                scope=scope,
                response_json=serialized,
            )
        )
    session.flush()


def is_email_suppressed(session: Session, email: str) -> bool:
    """Return True if the email address exists in the suppression list."""
    normalized = str(email or "").strip().lower()
    if not normalized:
        return False
    entry = session.scalar(select(SuppressionEntry.id).where(SuppressionEntry.email == normalized))
    return entry is not None


def add_suppression(
    session: Session,
    *,
    email: str,
    reason: str,
    source: str,
    actor: str,
    sdr_id: str = "system",
) -> SuppressionEntry:
    """Add or update an opt-out email in the global suppression list with audit logging."""
    normalized = validate_email_address(email).lower()
    existing = session.scalar(select(SuppressionEntry).where(SuppressionEntry.email == normalized))
    if existing is not None:
        existing.reason = reason
        existing.source = source
        entry = existing
    else:
        entry = SuppressionEntry(
            email=normalized,
            reason=reason,
            source=source,
        )
        session.add(entry)
    session.flush()

    record_audit_event(
        session,
        actor=actor,
        sdr_id=sdr_id,
        action="suppression.add",
        resource_type="suppression",
        resource_id=normalized,
        metadata={"reason": reason, "source": source},
    )
    return entry


def create_pending_approvals(
    session: Session,
    *,
    run_id: str,
    sdr_id: str,
    items: list[BriefingItem],
    sdr_timezone: str = "Asia/Bangkok",
) -> list[str]:
    """
    Create paired `calendar_schedule` and `prospect_email` `OutboundApproval` rows
    (`status='pending_approval'`) for every prioritized lead in the briefing.
    Returns the ordered list of created approval IDs.
    """
    created_ids: list[str] = []

    for raw_item in items:
        item = (
            raw_item
            if isinstance(raw_item, BriefingItem)
            else BriefingItem.model_validate(raw_item)
        )
        lead = item.lead
        draft = item.email_draft

        cal_id = uuid.uuid4().hex
        cal_payload = {
            "lead_id": lead.id,
            "lead_name": lead.name,
            "company": lead.company,
            "email_subject": draft.subject,
            "deal_value": float(lead.deal_value),
            "sdr_timezone": sdr_timezone,
            "proposed_events": [ev.model_dump(mode="json") for ev in item.calendar_schedule],
        }
        session.add(
            OutboundApproval(
                id=cal_id,
                run_id=run_id,
                sdr_id=sdr_id,
                lead_id=lead.id,
                lead_name=lead.name,
                company=lead.company,
                action_type=ApprovalActionType.CALENDAR_SCHEDULE.value,
                status=ApprovalStatus.PENDING_APPROVAL.value,
                payload_json=json.dumps(cal_payload, ensure_ascii=False),
            )
        )
        created_ids.append(cal_id)

        email_id = uuid.uuid4().hex
        email_payload = {
            "lead_id": lead.id,
            "lead_name": lead.name,
            "company": lead.company,
            "to": str(lead.email),
            "subject": draft.subject,
            "body": draft.body,
            "opening_hook": draft.opening_hook,
            "personalization_notes": draft.personalization_notes,
        }
        session.add(
            OutboundApproval(
                id=email_id,
                run_id=run_id,
                sdr_id=sdr_id,
                lead_id=lead.id,
                lead_name=lead.name,
                company=lead.company,
                action_type=ApprovalActionType.PROSPECT_EMAIL.value,
                status=ApprovalStatus.PENDING_APPROVAL.value,
                payload_json=json.dumps(email_payload, ensure_ascii=False),
            )
        )
        created_ids.append(email_id)

    session.flush()
    record_audit_event(
        session,
        actor="system",
        sdr_id=sdr_id,
        action="approvals.created",
        resource_type="pipeline_run",
        resource_id=run_id,
        metadata={"count": len(created_ids), "approval_ids": created_ids},
    )
    return created_ids


def _resolve_sdr_token_store(
    session: Session,
    *,
    sdr_id: str,
    provider: str,
    scopes: list[str],
    settings: Settings,
) -> Any | None:
    has_token = session.scalar(
        select(OAuthTokenRecord.id).where(
            OAuthTokenRecord.sdr_id == sdr_id,
            OAuthTokenRecord.provider == provider,
        )
    )
    if has_token is None:
        return None
    store = OAuthTokenStore(
        session,
        encryption_key=settings.token_encryption_key_value,
        app_env=settings.app_env,
    )
    return store.build_refresh_saver(sdr_id, provider, scopes=scopes)


def _best_effort_crm_writeback(
    session: Session,
    *,
    approval: OutboundApproval,
    actor: str,
    settings: Settings,
) -> None:
    summary = f"Executed approved {approval.action_type} (approval={approval.id}, actor={actor})"
    try:
        PostgresCRMRepository(session).log_activity(approval.lead_id, approval.action_type, summary)
    except Exception as exc:
        log_warning(
            "Local CRM activity write-back skipped for lead %s: %s",
            approval.lead_id,
            exc,
        )

    if settings.crm_backend == "hubspot" and settings.hubspot_access_token_value:
        try:
            HubSpotCRMRepository(settings.hubspot_access_token_value).log_activity(
                approval.lead_id, approval.action_type, summary
            )
        except Exception as exc:
            log_warning(
                "HubSpot CRM activity write-back failed for lead %s: %s",
                approval.lead_id,
                exc,
            )


def approve_and_execute(
    session: Session,
    approval_id: str,
    *,
    actor: str,
    edited_subject: str | None = None,
    edited_body: str | None = None,
    settings: Settings | None = None,
) -> OutboundApproval:
    """
    Approve and execute a single outbound action (`calendar_schedule` or `prospect_email`).

    Enforces:
    - Idempotency (`approval:{approval_id}`): returns existing executed record without duplicating side effects.
    - Emergency kill switch (`assert_outbound_enabled`).
    - Suppression list & `do_not_contact` check before sending prospect emails.
    - Per-SDR encrypted OAuth credentials when configured.
    - Audit trail & best-effort CRM activity write-back.
    """
    approval = session.get(OutboundApproval, approval_id)
    if approval is None:
        raise ValueError(f"OutboundApproval '{approval_id}' not found.")

    idem_key = f"approval:{approval_id}"
    existing_idem = check_idempotency(session, idem_key, _APPROVAL_IDEMPOTENCY_SCOPE)
    if existing_idem is not None or approval.status == ApprovalStatus.EXECUTED.value:
        return approval

    if approval.status == ApprovalStatus.REJECTED.value:
        raise PolicyViolationError(
            f"OutboundApproval '{approval_id}' was already rejected and cannot be executed."
        )

    runtime_settings = settings or get_settings()
    assert_outbound_enabled(kill_switch=runtime_settings.emergency_kill_switch, dry_run=False)

    payload = json.loads(approval.payload_json or "{}")
    if not isinstance(payload, dict):
        raise ValueError(f"Corrupt payload_json on approval '{approval_id}'.")

    if edited_subject is not None:
        clean_subject = validate_no_crlf(edited_subject, field_name="subject").strip()
        if not clean_subject:
            raise ValueError("edited_subject must not be blank.")
        if approval.action_type == ApprovalActionType.CALENDAR_SCHEDULE.value:
            payload["email_subject"] = clean_subject
        else:
            payload["subject"] = clean_subject

    if edited_body is not None:
        clean_body = edited_body.strip()
        if not clean_body:
            raise ValueError("edited_body must not be blank.")
        payload["body"] = clean_body

    now = utcnow()
    approval.payload_json = json.dumps(payload, ensure_ascii=False)
    approval.reviewed_by = actor
    approval.reviewed_at = now
    approval.status = ApprovalStatus.APPROVED.value

    if approval.action_type == ApprovalActionType.PROSPECT_EMAIL.value:
        recipient = validate_email_address(str(payload.get("to") or ""))
        lead_rec = session.get(LeadRecord, approval.lead_id)
        is_dnc = bool(lead_rec and lead_rec.do_not_contact)
        if is_email_suppressed(session, recipient) or is_dnc:
            approval.status = ApprovalStatus.FAILED.value
            approval.result_json = json.dumps(
                {
                    "blocked": True,
                    "reason": "Recipient is suppressed or marked do_not_contact.",
                },
                ensure_ascii=False,
            )
            session.flush()
            record_audit_event(
                session,
                actor=actor,
                sdr_id=approval.sdr_id,
                action="approval.blocked_suppressed",
                resource_type="outbound_approval",
                resource_id=approval.id,
                metadata={"lead_id": approval.lead_id},
            )
            raise PolicyViolationError(
                "Prospect email blocked: recipient is on the suppression list or marked do_not_contact."
            )

    try:
        result_payload: dict[str, Any]
        if approval.action_type == ApprovalActionType.CALENDAR_SCHEDULE.value:
            token_store = _resolve_sdr_token_store(
                session,
                sdr_id=approval.sdr_id,
                provider="google_calendar",
                scopes=CALENDAR_SCOPES,
                settings=runtime_settings,
            )
            events = create_followup_schedule(
                lead_name=str(payload.get("lead_name") or approval.lead_name),
                email_subject=str(
                    payload.get("email_subject") or payload.get("subject") or "Follow-up"
                ),
                deal_value=float(payload.get("deal_value", 0.0)),
                integration_mode=runtime_settings.integration_mode,
                sdr_timezone=str(payload.get("sdr_timezone") or "Asia/Bangkok"),
                idempotency_prefix=idem_key,
                token_store=token_store,
            )
            result_payload = {
                "action_type": ApprovalActionType.CALENDAR_SCHEDULE.value,
                "events": events,
                "count": len(events),
            }
        elif approval.action_type == ApprovalActionType.PROSPECT_EMAIL.value:
            token_store = _resolve_sdr_token_store(
                session,
                sdr_id=approval.sdr_id,
                provider="google_gmail",
                scopes=GMAIL_SCOPES,
                settings=runtime_settings,
            )
            delivery = send_email_via_gmail(
                to=validate_email_address(str(payload.get("to") or "")),
                subject=validate_no_crlf(str(payload.get("subject") or ""), field_name="subject"),
                body=str(payload.get("body") or ""),
                integration_mode=runtime_settings.integration_mode,
                token_store=token_store,
            )
            result_payload = {
                "action_type": ApprovalActionType.PROSPECT_EMAIL.value,
                **delivery.model_dump(mode="json"),
            }
        else:
            raise ValueError(f"Unsupported approval action_type: '{approval.action_type}'.")
    except Exception as exc:
        approval.status = ApprovalStatus.FAILED.value
        approval.result_json = json.dumps({"error": mask_pii(str(exc))}, ensure_ascii=False)
        session.flush()
        record_audit_event(
            session,
            actor=actor,
            sdr_id=approval.sdr_id,
            action="approval.failed",
            resource_type="outbound_approval",
            resource_id=approval.id,
            metadata={"error": mask_pii(str(exc))},
        )
        raise

    approval.status = ApprovalStatus.EXECUTED.value
    approval.executed_at = utcnow()
    approval.result_json = json.dumps(result_payload, ensure_ascii=False, default=str)
    save_idempotency(session, idem_key, _APPROVAL_IDEMPOTENCY_SCOPE, result_payload)
    record_audit_event(
        session,
        actor=actor,
        sdr_id=approval.sdr_id,
        action=f"approval.executed.{approval.action_type}",
        resource_type="outbound_approval",
        resource_id=approval.id,
        metadata={"lead_id": approval.lead_id, "run_id": approval.run_id},
    )
    _best_effort_crm_writeback(
        session,
        approval=approval,
        actor=actor,
        settings=runtime_settings,
    )
    session.flush()
    return approval


def reject_approval(
    session: Session,
    approval_id: str,
    *,
    actor: str,
    reason: str = "",
) -> OutboundApproval:
    """Reject a pending outbound approval and record an audit event."""
    approval = session.get(OutboundApproval, approval_id)
    if approval is None:
        raise ValueError(f"OutboundApproval '{approval_id}' not found.")

    if approval.status == ApprovalStatus.EXECUTED.value:
        raise PolicyViolationError(
            f"OutboundApproval '{approval_id}' has already been executed and cannot be rejected."
        )

    approval.status = ApprovalStatus.REJECTED.value
    approval.reviewed_by = actor
    approval.reviewed_at = utcnow()
    approval.result_json = json.dumps({"rejected": True, "reason": reason}, ensure_ascii=False)
    session.flush()

    record_audit_event(
        session,
        actor=actor,
        sdr_id=approval.sdr_id,
        action="approval.rejected",
        resource_type="outbound_approval",
        resource_id=approval.id,
        metadata={"reason": reason, "lead_id": approval.lead_id},
    )
    return approval


__all__ = [
    "add_suppression",
    "approve_and_execute",
    "check_idempotency",
    "create_pending_approvals",
    "is_email_suppressed",
    "record_audit_event",
    "reject_approval",
    "save_idempotency",
]
