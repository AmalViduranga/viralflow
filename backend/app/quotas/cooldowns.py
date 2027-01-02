"""Durable cross-process provider cooldown and HTTP 402 block persistence (VF-049/VF-049A).

Uses an explicit ``ProviderCooldownStore`` protocol so cooldown and
``billing_required_blocked`` state survives process restarts and is shared
across all independent workers without:
- Modifying the committed 19-table schema prematurely, or
- Fabricating zero-unit consumption rows or overloading ``api_usage`` fields.

The default ``AuditLogProviderCooldownStore`` persists sanitized operational
state events in ``audit_logs`` using ``entity_type = 'quota_provider_state'``
and a deterministic UUIDv5 ``entity_id`` per ``(provider, model_id,
quota_scope)``, hitting the existing composite B-tree index
``ix_audit_logs_entity_type_entity_id`` directly.

Fail-closed corruption safety:
- If the latest persisted ``quota_provider_state`` audit record is malformed
  (non-dict details, mismatched provider/model/scope, invalid timestamp, or
  non-boolean ``billing_required_blocked``), ``get_latest_state`` returns a
  fail-closed ``billing_required_blocked=True`` state (``reason =
  'corrupt_provider_quota_state'``) rather than silently treating the provider
  as eligible.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.audit_log import AuditLog
from app.quotas.contracts import ProviderCooldownState, sanitize_failure_code

QUOTA_PROVIDER_STATE_ENTITY_TYPE = "quota_provider_state"
AUDIT_ACTION_COOLDOWN_RECORDED = "quota.provider_cooldown_recorded"
AUDIT_ACTION_BILLING_BLOCKED = "quota.provider_billing_blocked"
AUDIT_ACTION_BLOCK_CLEARED = "quota.provider_block_cleared"

_QUOTA_STATE_NAMESPACE = uuid.UUID("7f3b54f8-9c3d-4a56-9a3a-1b7d4298c4e1")


def provider_state_entity_id(
    *,
    provider: str,
    model_id: str,
    quota_scope: str,
) -> uuid.UUID:
    """Derive a deterministic UUIDv5 entity ID for ``(provider, model_id, quota_scope)``."""
    canonical = f"{provider}\x00{model_id}\x00{quota_scope}"
    return uuid.uuid5(_QUOTA_STATE_NAMESPACE, canonical)


class ProviderCooldownStore(Protocol):
    """Pluggable durable store for cross-process provider cooldowns and 402 blocks."""

    def record_state(
        self,
        db: Session,
        *,
        provider: str,
        model_id: str,
        quota_scope: str,
        cooldown_until: datetime | None,
        billing_required_blocked: bool,
        reason: str,
        http_status_code: int | None,
        db_now: datetime,
        channel_id: uuid.UUID | None = None,
    ) -> ProviderCooldownState:
        """Durably persist a cooldown or billing-required block transition."""
        ...

    def clear_state(
        self,
        db: Session,
        *,
        provider: str,
        model_id: str,
        quota_scope: str,
        reason: str,
        db_now: datetime,
    ) -> ProviderCooldownState:
        """Durably record an explicit operator clear of cooldown/billing block."""
        ...

    def get_latest_state(
        self,
        db: Session,
        *,
        provider: str,
        model_id: str,
        quota_scope: str,
    ) -> ProviderCooldownState | None:
        """Fetch the most recent durable state for ``(provider, model_id, quota_scope)``."""
        ...


def _parse_iso_utc_strict(raw: object) -> tuple[bool, datetime | None]:
    if raw is None:
        return True, None
    if not isinstance(raw, str) or not raw:
        return False, None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return False, None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return False, None
    return True, parsed.astimezone(UTC)


def _coerce_utc_ts(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class AuditLogProviderCooldownStore:
    """Durable PostgreSQL-backed cooldown store backed by indexed ``audit_logs`` events."""

    def record_state(
        self,
        db: Session,
        *,
        provider: str,
        model_id: str,
        quota_scope: str,
        cooldown_until: datetime | None,
        billing_required_blocked: bool,
        reason: str,
        http_status_code: int | None,
        db_now: datetime,
        channel_id: uuid.UUID | None = None,
    ) -> ProviderCooldownState:
        entity_id = provider_state_entity_id(
            provider=provider,
            model_id=model_id,
            quota_scope=quota_scope,
        )
        safe_reason = sanitize_failure_code(reason, strict=False) or "rate_limited"

        existing = self.get_latest_state(
            db,
            provider=provider,
            model_id=model_id,
            quota_scope=quota_scope,
        )
        # Preserve an existing billing_required_blocked flag unless explicitly cleared,
        # and extend cooldown_until monotonically so shorter waits never shorten longer waits.
        effective_billing_blocked = billing_required_blocked or (
            existing is not None and existing.billing_required_blocked
        )
        effective_cooldown_until = cooldown_until
        if existing is not None and existing.cooldown_until is not None:
            if effective_cooldown_until is None or existing.cooldown_until > effective_cooldown_until:
                if existing.cooldown_until > db_now:
                    effective_cooldown_until = existing.cooldown_until

        effective_ts = db_now
        if existing is not None and existing.recorded_at is not None and effective_ts <= existing.recorded_at:
            effective_ts = existing.recorded_at + timedelta(microseconds=1)

        action = (
            AUDIT_ACTION_BILLING_BLOCKED
            if effective_billing_blocked
            else AUDIT_ACTION_COOLDOWN_RECORDED
        )
        entry = AuditLog(
            id=uuid.uuid4(),
            actor_id=None,
            channel_id=channel_id,
            action=action,
            entity_type=QUOTA_PROVIDER_STATE_ENTITY_TYPE,
            entity_id=entity_id,
            details={
                "provider": provider,
                "model_id": model_id,
                "quota_scope": quota_scope,
                "billing_required_blocked": effective_billing_blocked,
                "cooldown_until": (
                    effective_cooldown_until.astimezone(UTC).isoformat()
                    if effective_cooldown_until is not None
                    else None
                ),
                "http_status_code": http_status_code,
                "reason": safe_reason,
            },
            created_at=effective_ts,
        )
        db.add(entry)
        db.flush()

        return ProviderCooldownState(
            provider=provider,
            model_id=model_id,
            quota_scope=quota_scope,
            cooldown_until=effective_cooldown_until,
            billing_required_blocked=effective_billing_blocked,
            reason=safe_reason,
            http_status_code=http_status_code,
            recorded_at=effective_ts,
        )

    def clear_state(
        self,
        db: Session,
        *,
        provider: str,
        model_id: str,
        quota_scope: str,
        reason: str,
        db_now: datetime,
    ) -> ProviderCooldownState:
        entity_id = provider_state_entity_id(
            provider=provider,
            model_id=model_id,
            quota_scope=quota_scope,
        )
        safe_reason = sanitize_failure_code(reason, strict=False) or "operator_review_cleared"

        existing = self.get_latest_state(
            db,
            provider=provider,
            model_id=model_id,
            quota_scope=quota_scope,
        )
        effective_ts = db_now
        if existing is not None and existing.recorded_at is not None and effective_ts <= existing.recorded_at:
            effective_ts = existing.recorded_at + timedelta(microseconds=1)

        entry = AuditLog(
            id=uuid.uuid4(),
            actor_id=None,
            channel_id=None,
            action=AUDIT_ACTION_BLOCK_CLEARED,
            entity_type=QUOTA_PROVIDER_STATE_ENTITY_TYPE,
            entity_id=entity_id,
            details={
                "provider": provider,
                "model_id": model_id,
                "quota_scope": quota_scope,
                "billing_required_blocked": False,
                "cooldown_until": None,
                "http_status_code": None,
                "reason": safe_reason,
            },
            created_at=effective_ts,
        )
        db.add(entry)
        db.flush()
        return ProviderCooldownState(
            provider=provider,
            model_id=model_id,
            quota_scope=quota_scope,
            cooldown_until=None,
            billing_required_blocked=False,
            reason=safe_reason,
            http_status_code=None,
            recorded_at=effective_ts,
        )

    def get_latest_state(
        self,
        db: Session,
        *,
        provider: str,
        model_id: str,
        quota_scope: str,
    ) -> ProviderCooldownState | None:
        entity_id = provider_state_entity_id(
            provider=provider,
            model_id=model_id,
            quota_scope=quota_scope,
        )
        stmt = (
            select(AuditLog)
            .where(
                AuditLog.entity_type == QUOTA_PROVIDER_STATE_ENTITY_TYPE,
                AuditLog.entity_id == entity_id,
            )
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(1)
        )
        row = db.execute(
            stmt,
            execution_options={"populate_existing": True},
        ).scalar_one_or_none()
        if row is None:
            return None

        recorded_at = _coerce_utc_ts(row.created_at)
        details = row.details
        if not isinstance(details, dict):
            return ProviderCooldownState(
                provider=provider,
                model_id=model_id,
                quota_scope=quota_scope,
                cooldown_until=None,
                billing_required_blocked=True,
                reason="corrupt_provider_quota_state",
                http_status_code=None,
                recorded_at=recorded_at,
            )

        raw_blocked = details.get("billing_required_blocked")
        valid_ts, parsed_cooldown = _parse_iso_utc_strict(details.get("cooldown_until"))
        if (
            details.get("provider") != provider
            or details.get("model_id") != model_id
            or details.get("quota_scope") != quota_scope
            or not isinstance(raw_blocked, bool)
            or not valid_ts
        ):
            return ProviderCooldownState(
                provider=provider,
                model_id=model_id,
                quota_scope=quota_scope,
                cooldown_until=None,
                billing_required_blocked=True,
                reason="corrupt_provider_quota_state",
                http_status_code=None,
                recorded_at=recorded_at,
            )

        raw_status = details.get("http_status_code")
        safe_status = (
            int(raw_status)
            if isinstance(raw_status, int) and not isinstance(raw_status, bool)
            else None
        )
        raw_reason = details.get("reason")
        safe_reason = (
            sanitize_failure_code(raw_reason, strict=False)
            if isinstance(raw_reason, str)
            else None
        )
        return ProviderCooldownState(
            provider=provider,
            model_id=model_id,
            quota_scope=quota_scope,
            cooldown_until=parsed_cooldown,
            billing_required_blocked=raw_blocked,
            reason=safe_reason,
            http_status_code=safe_status,
            recorded_at=recorded_at,
        )
