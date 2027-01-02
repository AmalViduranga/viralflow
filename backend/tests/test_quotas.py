"""Comprehensive deterministic offline unit tests for ViralFlow QuotaService (VF-049)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import dataclasses
import inspect
import os
import subprocess
import sys
import uuid

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import BACKEND_DIR
from app.models.api_usage import (
    ApiUsage,
    ApiUsageMetric,
    ApiUsageState,
    ApiUsageWindowKind,
)
from app.quotas import (
    ALLOWED_QUOTA_FAILURE_CODES,
    ALLOWED_QUOTA_TRANSITIONS,
    ConfirmQuotaCommand,
    CooldownPolicy,
    MAX_REPRESENTABLE_COOLDOWN_UTC,
    MarkDispatchingCommand,
    MarkQuotaUnknownCommand,
    MetricLimitPolicy,
    MetricUsageRequest,
    ModelQuotaPolicy,
    ProviderBillingBlockedError,
    ProviderCooldownActiveError,
    ProviderDisabledError,
    ProviderFreeTierIneligibleError,
    ProviderQuotaPolicy,
    QUOTA_LOCAL_ESTIMATE_DISCLAIMER,
    QuotaConfigurationError,
    QuotaConfirmationConflictError,
    QuotaExhaustedError,
    QuotaIdempotencyConflictError,
    QuotaPolicyRegistry,
    QuotaReservationExpiredError,
    QuotaReservationNotFoundError,
    QuotaService,
    QuotaStateTransitionError,
    QuotaStorageUnavailableError,
    QuotaValidationError,
    ReconcileStaleReservationsResult,
    RecordProviderCooldownCommand,
    ReleaseQuotaCommand,
    ReserveQuotaCommand,
    calendar_lock_target,
    compute_backoff_delay,
    compute_calendar_day_bounds,
    parse_retry_after,
    physical_attempt_lock_target,
    request_key_lock_target,
    rolling_lock_target,
    run_stale_reconciliation_batch,
    sanitize_failure_code,
    sorted_unique_lock_keys,
    validate_quota_transition,
)


def _create_sqlite_quota_factory() -> tuple[Engine, sessionmaker[Session]]:
    """Create an isolated FK-enforced SQLite schema mirroring api_usage + audit_logs."""
    engine = create_engine("sqlite:///:memory:")
    event.listen(
        engine,
        "connect",
        lambda dbapi_conn, _record: dbapi_conn.execute("PRAGMA foreign_keys = ON"),
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE users ("
                "id CHAR(32) PRIMARY KEY, "
                "email TEXT NOT NULL UNIQUE, "
                "password_hash TEXT NOT NULL)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE channels ("
                "id CHAR(32) PRIMARY KEY, "
                "owner_id CHAR(32) NOT NULL REFERENCES users(id) ON DELETE RESTRICT, "
                "slug TEXT NOT NULL UNIQUE, "
                "display_name TEXT NOT NULL)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE jobs ("
                "id CHAR(32) PRIMARY KEY, "
                "channel_id CHAR(32) NOT NULL REFERENCES channels(id) ON DELETE RESTRICT, "
                "status TEXT NOT NULL DEFAULT 'running')"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE job_attempts ("
                "id CHAR(32) PRIMARY KEY, "
                "job_id CHAR(32) NOT NULL REFERENCES jobs(id) ON DELETE RESTRICT, "
                "status TEXT NOT NULL DEFAULT 'running')"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE audit_logs ("
                "id CHAR(32) PRIMARY KEY, "
                "actor_id CHAR(32) REFERENCES users(id) ON DELETE RESTRICT, "
                "channel_id CHAR(32) REFERENCES channels(id) ON DELETE RESTRICT, "
                "action TEXT NOT NULL, "
                "entity_type TEXT NOT NULL, "
                "entity_id CHAR(32), "
                "details JSON NOT NULL DEFAULT '{}', "
                "created_at DATETIME NOT NULL)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE api_usage ("
                "id CHAR(32) PRIMARY KEY, "
                "provider TEXT NOT NULL, "
                "model_id TEXT NOT NULL DEFAULT '', "
                "quota_scope TEXT NOT NULL, "
                "metric TEXT NOT NULL, "
                "logical_operation_id TEXT NOT NULL, "
                "physical_attempt_id CHAR(32) NOT NULL, "
                "request_key TEXT NOT NULL, "
                "channel_id CHAR(32) REFERENCES channels(id) ON DELETE RESTRICT, "
                "job_id CHAR(32) REFERENCES jobs(id) ON DELETE SET NULL, "
                "job_attempt_id CHAR(32) REFERENCES job_attempts(id) ON DELETE SET NULL, "
                "window_kind TEXT NOT NULL, "
                "bucket_start DATETIME NOT NULL, "
                "bucket_end DATETIME NOT NULL, "
                "units_reserved INTEGER NOT NULL, "
                "units_confirmed INTEGER, "
                "dispatched_at DATETIME, "
                "state TEXT NOT NULL DEFAULT 'reserved', "
                "expires_at DATETIME NOT NULL, "
                "reconciled_at DATETIME, "
                "provider_status_code INTEGER, "
                "failure_code TEXT, "
                "created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL, "
                "UNIQUE (provider, model_id, quota_scope, metric, request_key))"
            )
        )
    return engine, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _seed_channels(db: Session, count: int = 2) -> list[uuid.UUID]:
    owner_id = uuid.uuid4()
    db.execute(
        text("INSERT INTO users (id, email, password_hash) VALUES (:id, 'admin@test.invalid', 'hash')"),
        {"id": owner_id.hex},
    )
    channel_ids: list[uuid.UUID] = []
    for idx in range(count):
        cid = uuid.uuid4()
        db.execute(
            text(
                "INSERT INTO channels (id, owner_id, slug, display_name) "
                "VALUES (:id, :owner, :slug, :name)"
            ),
            {"id": cid.hex, "owner": owner_id.hex, "slug": f"ch-{idx+1}", "name": f"Channel {idx+1}"},
        )
        channel_ids.append(cid)
    db.commit()
    return channel_ids


def _synthetic_gemini_policy(
    *,
    global_rpd: int = 10,
    global_rpd_margin: int = 1,
    global_rpd_channel_cap: int | None = 5,
    model_a_rpm: int = 2,
    model_a_tpm: int = 5_000,
    model_a_rpd: int = 8,
    model_b_rpm: int = 5,
    reservation_ttl_seconds: int = 120,
    stale_dispatch_timeout_seconds: int = 180,
) -> ProviderQuotaPolicy:
    return ProviderQuotaPolicy(
        provider="gemini",
        quota_scope="gemini_test_project",
        enabled=True,
        free_tier_eligible=True,
        free_tier_only=True,
        global_limits=(
            MetricLimitPolicy(
                metric=ApiUsageMetric.RPD,
                limit=global_rpd,
                window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                reset_timezone="America/Los_Angeles",
                safety_margin=global_rpd_margin,
                channel_fairness_cap=global_rpd_channel_cap,
            ),
        ),
        models=(
            ModelQuotaPolicy(
                model_id="synth-flash-a",
                enabled=True,
                free_tier_eligible=True,
                limits=(
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.RPM,
                        limit=model_a_rpm,
                        window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                        window_seconds=60,
                    ),
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.TPM,
                        limit=model_a_tpm,
                        window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                        window_seconds=60,
                    ),
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.RPD,
                        limit=model_a_rpd,
                        window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                        reset_timezone="America/Los_Angeles",
                    ),
                ),
            ),
            ModelQuotaPolicy(
                model_id="synth-flash-b",
                enabled=True,
                free_tier_eligible=True,
                limits=(
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.RPM,
                        limit=model_b_rpm,
                        window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                        window_seconds=60,
                    ),
                ),
            ),
        ),
        reservation_ttl_seconds=reservation_ttl_seconds,
        stale_dispatch_timeout_seconds=stale_dispatch_timeout_seconds,
    )


def _synthetic_youtube_policy(*, daily_units: int = 100, margin: int = 10) -> ProviderQuotaPolicy:
    return ProviderQuotaPolicy(
        provider="youtube",
        quota_scope="youtube_test_project",
        enabled=True,
        free_tier_eligible=True,
        free_tier_only=True,
        global_limits=(
            MetricLimitPolicy(
                metric=ApiUsageMetric.QUOTA_UNITS,
                limit=daily_units,
                window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                reset_timezone="America/Los_Angeles",
                safety_margin=margin,
            ),
        ),
    )


# ---------------------------------------------------------------------------
# A. Policy Validation & Fail-Closed Configuration
# ---------------------------------------------------------------------------


def test_policy_validation_rejects_invalid_configurations() -> None:
    """Invalid limits, margins, timezones, duplicates, and paid-fallback flags fail closed."""
    with pytest.raises(QuotaConfigurationError):
        MetricLimitPolicy(
            metric=ApiUsageMetric.RPM,
            limit=-1,
            window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
            window_seconds=60,
        )

    with pytest.raises(QuotaConfigurationError):
        MetricLimitPolicy(
            metric=ApiUsageMetric.RPD,
            limit=10,
            window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
            reset_timezone="Not/A_Real_Timezone",
        )

    with pytest.raises(QuotaConfigurationError):
        MetricLimitPolicy(
            metric=ApiUsageMetric.RPM,
            limit=10,
            window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
            window_seconds=60,
            safety_margin=11,
        )

    with pytest.raises(QuotaConfigurationError):
        MetricLimitPolicy(
            metric=ApiUsageMetric.RPM,
            limit=10,
            window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
            window_seconds=None,
        )

    with pytest.raises(QuotaConfigurationError):
        MetricLimitPolicy(
            metric=ApiUsageMetric.RPD,
            limit=10,
            window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
            reset_timezone="America/Los_Angeles",
            window_seconds=60,
        )

    with pytest.raises(QuotaConfigurationError):
        MetricLimitPolicy(
            metric=ApiUsageMetric.RPD,
            limit=10,
            safety_margin=3,
            channel_fairness_cap=8,  # exceeds effective_limit=7
            window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
            reset_timezone="America/Los_Angeles",
        )

    # free_tier_only=False strictly prohibited
    with pytest.raises(QuotaConfigurationError):
        ProviderQuotaPolicy(
            provider="gemini",
            quota_scope="proj",
            enabled=True,
            free_tier_eligible=True,
            free_tier_only=False,
            global_limits=(
                MetricLimitPolicy(
                    metric=ApiUsageMetric.RPD,
                    limit=10,
                    window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                    reset_timezone="UTC",
                ),
            ),
        )

    # Enabled provider with zero configured limits fails closed
    with pytest.raises(QuotaConfigurationError):
        ProviderQuotaPolicy(
            provider="gemini",
            quota_scope="proj",
            enabled=True,
            free_tier_eligible=True,
            global_limits=(),
        )

    # Duplicate metrics rejected
    with pytest.raises(QuotaConfigurationError):
        ProviderQuotaPolicy(
            provider="gemini",
            quota_scope="proj",
            enabled=True,
            free_tier_eligible=True,
            global_limits=(
                MetricLimitPolicy(
                    metric=ApiUsageMetric.RPM,
                    limit=5,
                    window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                    window_seconds=60,
                ),
                MetricLimitPolicy(
                    metric=ApiUsageMetric.RPM,
                    limit=10,
                    window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                    window_seconds=60,
                ),
            ),
        )

    # Mismatched window_kind between global and model on same metric rejected
    with pytest.raises(QuotaConfigurationError):
        ProviderQuotaPolicy(
            provider="gemini",
            quota_scope="proj",
            enabled=True,
            free_tier_eligible=True,
            global_limits=(
                MetricLimitPolicy(
                    metric=ApiUsageMetric.RPD,
                    limit=100,
                    window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                    reset_timezone="America/Los_Angeles",
                ),
            ),
            models=(
                ModelQuotaPolicy(
                    model_id="m1",
                    enabled=True,
                    free_tier_eligible=True,
                    limits=(
                        MetricLimitPolicy(
                            metric=ApiUsageMetric.RPD,
                            limit=50,
                            window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                            reset_timezone="UTC",
                        ),
                    ),
                ),
            ),
        )


def test_disabled_ineligible_and_zero_budget_providers_fail_closed() -> None:
    """Disabled, unverified-free-tier, unallowlisted-model, and zero-budget policies fail closed."""
    engine, factory = _create_sqlite_quota_factory()
    now = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)
    registry = QuotaPolicyRegistry(
        (
            ProviderQuotaPolicy(
                provider="groq",
                quota_scope="groq_org",
                enabled=False,
                free_tier_eligible=True,
                disabled_reason="Disabled by default until explicitly enabled.",
            ),
            ProviderQuotaPolicy(
                provider="unverified",
                quota_scope="unv_scope",
                enabled=True,
                free_tier_eligible=False,
                global_limits=(
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.RPD,
                        limit=10,
                        window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                        reset_timezone="UTC",
                    ),
                ),
            ),
            ProviderQuotaPolicy(
                provider="zero_cap",
                quota_scope="zero_scope",
                enabled=True,
                free_tier_eligible=True,
                global_limits=(
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.RPD,
                        limit=5,
                        safety_margin=5,  # effective_limit == 0
                        window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                        reset_timezone="UTC",
                    ),
                ),
            ),
            _synthetic_gemini_policy(),
        )
    )
    svc = QuotaService(registry, now_fn=lambda: now)
    try:
        with factory() as db:
            with pytest.raises(ProviderDisabledError):
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="groq",
                        logical_operation_id="op-1",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-groq",
                        requested_metrics=(MetricUsageRequest(ApiUsageMetric.RPD, 1),),
                    ),
                )
            with pytest.raises(ProviderFreeTierIneligibleError):
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="unverified",
                        logical_operation_id="op-2",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-unv",
                        requested_metrics=(MetricUsageRequest(ApiUsageMetric.RPD, 1),),
                    ),
                )
            with pytest.raises(QuotaExhaustedError):
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="zero_cap",
                        logical_operation_id="op-3",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-zero",
                        requested_metrics=(MetricUsageRequest(ApiUsageMetric.RPD, 1),),
                    ),
                )
            with pytest.raises(ProviderDisabledError):
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="unallowlisted-model",
                        logical_operation_id="op-4",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-bad-model",
                        requested_metrics=(MetricUsageRequest(ApiUsageMetric.RPD, 1),),
                    ),
                )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# B. Reservation, Multi-Metric Atomicity, Global/Model/Channel Fairness & Idempotency
# ---------------------------------------------------------------------------


def test_atomic_multi_metric_reservation_global_model_channel_and_idempotency() -> None:
    """Multi-metric reserve is all-or-nothing, enforces global+model+channel caps, and replays idempotently."""
    engine, factory = _create_sqlite_quota_factory()
    now = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)
    registry = QuotaPolicyRegistry(
        (
            _synthetic_gemini_policy(
                global_rpd=5,
                global_rpd_margin=1,  # effective global RPD = 4
                global_rpd_channel_cap=2,
                model_a_rpm=10,
                model_a_tpm=3_000,
                model_a_rpd=4,
            ),
            _synthetic_youtube_policy(daily_units=10, margin=2),
        )
    )
    svc = QuotaService(registry, now_fn=lambda: now)
    try:
        with factory() as db:
            ch1, ch2, ch3 = _seed_channels(db, count=3)

            # 1. Single-metric global-only (model_id='') reservation for YouTube
            yt_res = svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="youtube",
                    model_id="",
                    logical_operation_id="yt-discover-1",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="yt-rk-1",
                    requested_metrics=(MetricUsageRequest(ApiUsageMetric.QUOTA_UNITS, 8),),
                ),
            )
            assert len(yt_res.rows) == 1
            assert yt_res.rows[0].model_id == ""
            assert yt_res.rows[0].units_reserved == 8
            # Next 1 unit exceeds effective limit (10 - 2 = 8)
            with pytest.raises(QuotaExhaustedError) as yt_exc:
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="youtube",
                        model_id="",
                        logical_operation_id="yt-discover-2",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="yt-rk-2",
                        requested_metrics=(MetricUsageRequest(ApiUsageMetric.QUOTA_UNITS, 1),),
                    ),
                )
            assert yt_exc.value.violated_metric == "quota_units"

            # 2. Failed multi-metric reservation (TPM=3500 > 3000) persists ZERO partial rows!
            with pytest.raises(QuotaExhaustedError) as tpm_exc:
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="synth-flash-a",
                        logical_operation_id="op-too-big",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="gem-rk-too-big",
                        channel_id=ch1,
                        requested_metrics=(
                            MetricUsageRequest(ApiUsageMetric.RPM, 1),
                            MetricUsageRequest(ApiUsageMetric.RPD, 1),
                            MetricUsageRequest(ApiUsageMetric.TPM, 3_500),
                        ),
                    ),
                )
            assert tpm_exc.value.violated_metric == "tpm"
            assert (
                db.execute(
                    select(ApiUsage).where(ApiUsage.request_key == "gem-rk-too-big")
                ).scalars().all()
                == []
            )

            # 3. Valid multi-metric reservation for ch1 + idempotent replay + conflicting replay
            pa1 = uuid.uuid4()
            cmd1 = ReserveQuotaCommand(
                provider="gemini",
                model_id="synth-flash-a",
                logical_operation_id="op-1",
                physical_attempt_id=pa1,
                request_key="gem-rk-1",
                channel_id=ch1,
                requested_metrics=(
                    MetricUsageRequest(ApiUsageMetric.RPM, 1),
                    MetricUsageRequest(ApiUsageMetric.RPD, 1),
                    MetricUsageRequest(ApiUsageMetric.TPM, 1_000),
                ),
            )
            res1 = svc.reserve_quota(db, cmd1)
            assert res1.idempotent_replay is False
            assert len(res1.rows) == 3

            replay = svc.reserve_quota(db, cmd1)
            assert replay.idempotent_replay is True
            assert [r.id for r in replay.rows] == [r.id for r in res1.rows]

            with pytest.raises(QuotaIdempotencyConflictError):
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="synth-flash-a",
                        logical_operation_id="op-1",
                        physical_attempt_id=pa1,
                        request_key="gem-rk-1",
                        channel_id=ch1,
                        requested_metrics=(
                            MetricUsageRequest(ApiUsageMetric.RPM, 1),
                            MetricUsageRequest(ApiUsageMetric.RPD, 1),
                            MetricUsageRequest(ApiUsageMetric.TPM, 1_500),  # mismatch!
                        ),
                    ),
                )

            # 4. Second call for ch1 hits channel fairness cap=2; 3rd call for ch1 blocked!
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-2",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="gem-rk-2",
                    channel_id=ch1,
                    requested_metrics=(
                        MetricUsageRequest(ApiUsageMetric.RPM, 1),
                        MetricUsageRequest(ApiUsageMetric.RPD, 1),
                        MetricUsageRequest(ApiUsageMetric.TPM, 500),
                    ),
                ),
            )
            with pytest.raises(QuotaExhaustedError) as ch_exc:
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="synth-flash-a",
                        logical_operation_id="op-3",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="gem-rk-3",
                        channel_id=ch1,
                        requested_metrics=(
                            MetricUsageRequest(ApiUsageMetric.RPM, 1),
                            MetricUsageRequest(ApiUsageMetric.RPD, 1),
                            MetricUsageRequest(ApiUsageMetric.TPM, 500),
                        ),
                    ),
                )
            assert ch_exc.value.is_channel_fairness_limit is True

            # 5. Channel 2 using a DIFFERENT model (synth-flash-b) shares the same global RPD=4!
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-b",
                    logical_operation_id="op-ch2-1",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="gem-rk-ch2-1",
                    channel_id=ch2,
                    requested_metrics=(
                        MetricUsageRequest(ApiUsageMetric.RPM, 1),
                        MetricUsageRequest(ApiUsageMetric.RPD, 1),
                    ),
                ),
            )
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-b",
                    logical_operation_id="op-ch2-2",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="gem-rk-ch2-2",
                    channel_id=ch2,
                    requested_metrics=(
                        MetricUsageRequest(ApiUsageMetric.RPM, 1),
                        MetricUsageRequest(ApiUsageMetric.RPD, 1),
                    ),
                ),
            )
            # Now global RPD active=4 == effective_limit (5 - 1 margin); even a fresh ch3 call fails!
            with pytest.raises(QuotaExhaustedError) as glob_exc:
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="synth-flash-b",
                        logical_operation_id="op-glob-5",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="gem-rk-glob-5",
                        channel_id=ch3,
                        requested_metrics=(
                            MetricUsageRequest(ApiUsageMetric.RPM, 1),
                            MetricUsageRequest(ApiUsageMetric.RPD, 1),
                        ),
                    ),
                )
            assert glob_exc.value.violated_scope == "global"
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# C. Rolling Windows, Delayed Dispatch, Calendar DST & Midnight Rollover
# ---------------------------------------------------------------------------


def test_rolling_window_delayed_dispatch_regression_scenario() -> None:
    """Exact Section 11 scenario: RPM=2, A@00:00->00:55, B@00:10, C blocked@01:05 & 01:10.000000, allowed@01:10.000001."""
    engine, factory = _create_sqlite_quota_factory()
    t0 = datetime(2027, 1, 15, 12, 0, 0, tzinfo=UTC)
    clock = [t0]
    registry = QuotaPolicyRegistry(
        (
            _synthetic_gemini_policy(
                global_rpd_channel_cap=None,
                model_a_rpm=2,
                reservation_ttl_seconds=120,
            ),
        )
    )
    svc = QuotaService(registry, now_fn=lambda: clock[0])
    mandatory = (
        MetricUsageRequest(ApiUsageMetric.RPD, 1),
        MetricUsageRequest(ApiUsageMetric.RPM, 1),
        MetricUsageRequest(ApiUsageMetric.TPM, 100),
    )
    try:
        with factory() as db:
            # 00:00 — Worker A reserves
            pa_a = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-a",
                    physical_attempt_id=pa_a,
                    request_key="rk-a",
                    requested_metrics=mandatory,
                ),
            )

            # 00:10 — Worker B reserves and dispatches immediately
            clock[0] = t0 + timedelta(seconds=10)
            pa_b = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-b",
                    physical_attempt_id=pa_b,
                    request_key="rk-b",
                    requested_metrics=mandatory,
                ),
            )
            svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_b,
                    request_key="rk-b",
                ),
            )
            svc.confirm_quota(
                db,
                ConfirmQuotaCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_b,
                    request_key="rk-b",
                    provider_status_code=200,
                ),
            )

            # 00:55 — Worker A finally dispatches (delayed 55s)
            clock[0] = t0 + timedelta(seconds=55)
            disp_a = svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_a,
                    request_key="rk-a",
                ),
            )
            assert disp_a.dispatched_at == t0 + timedelta(seconds=55)

            # 01:05 — Worker C MUST remain blocked (both B@00:10 and A@00:55 are in [00:05, 01:05])
            clock[0] = t0 + timedelta(seconds=65)
            with pytest.raises(QuotaExhaustedError) as c_exc:
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="synth-flash-a",
                        logical_operation_id="op-c",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-c-blocked",
                        requested_metrics=mandatory,
                    ),
                )
            assert c_exc.value.reset_at == t0 + timedelta(seconds=70, microseconds=1)
            assert c_exc.value.retry_after_seconds == 6

            # 01:10.000000 — Inclusive cutoff >= (00:10) still includes Worker B@00:10
            clock[0] = t0 + timedelta(seconds=70)
            with pytest.raises(QuotaExhaustedError):
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="synth-flash-a",
                        logical_operation_id="op-c",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-c-exact-boundary",
                        requested_metrics=mandatory,
                    ),
                )

            # 01:10.000001 — Worker B@00:10 aged out of inclusive rolling 60s window; Worker C succeeds!
            clock[0] = t0 + timedelta(seconds=70, microseconds=1)
            res_c = svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-c",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="rk-c-allowed",
                    requested_metrics=mandatory,
                ),
            )
            assert len(res_c.rows) == 3
    finally:
        engine.dispose()


def test_aged_out_pre_dispatch_reservation_revalidates_before_dispatch() -> None:
    """A pre-dispatch reservation older than the rolling window (TTL still valid) cannot bypass RPM."""
    engine, factory = _create_sqlite_quota_factory()
    t0 = datetime(2027, 1, 15, 12, 0, 0, tzinfo=UTC)
    clock = [t0]
    registry = QuotaPolicyRegistry(
        (
            _synthetic_gemini_policy(
                global_rpd_channel_cap=None,
                model_a_rpm=1,
                reservation_ttl_seconds=180,
            ),
        )
    )
    svc = QuotaService(registry, now_fn=lambda: clock[0])
    mandatory = (
        MetricUsageRequest(ApiUsageMetric.RPD, 1),
        MetricUsageRequest(ApiUsageMetric.RPM, 1),
        MetricUsageRequest(ApiUsageMetric.TPM, 100),
    )
    try:
        with factory() as db:
            # 00:00 — Worker A reserves with 180s TTL
            pa_a = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-aged",
                    physical_attempt_id=pa_a,
                    request_key="rk-aged-a",
                    requested_metrics=mandatory,
                ),
            )
            # 01:10 — Worker A's created_at aged out of 60s rolling window; Worker B takes the 1 RPM slot!
            clock[0] = t0 + timedelta(seconds=70)
            pa_b = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-b",
                    physical_attempt_id=pa_b,
                    request_key="rk-aged-b",
                    requested_metrics=mandatory,
                ),
            )
            svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_b,
                    request_key="rk-aged-b",
                ),
            )

            # 01:15 — Worker A attempts delayed dispatch -> MUST fail revalidation and durably release!
            clock[0] = t0 + timedelta(seconds=75)
            with pytest.raises(QuotaExhaustedError) as exc_info:
                svc.mark_dispatching(
                    db,
                    MarkDispatchingCommand(
                        provider="gemini",
                        quota_scope="gemini_test_project",
                        physical_attempt_id=pa_a,
                        request_key="rk-aged-a",
                    ),
                )
            assert exc_info.value.persisted_state == ApiUsageState.RELEASED.value
            rows_a = list(db.scalars(select(ApiUsage).where(ApiUsage.request_key == "rk-aged-a")))
            assert len(rows_a) == 3
            assert all(r.state == ApiUsageState.RELEASED.value for r in rows_a)
            assert all(r.dispatched_at is None for r in rows_a)
    finally:
        engine.dispose()


def test_pacific_calendar_day_boundaries_dst_leap_and_rollovers() -> None:
    """Calendar day calculations handle 24h, 23h spring DST, 25h autumn DST, month/year/leap rollovers."""
    # Normal winter PST day (UTC-8): 24 hours
    winter = compute_calendar_day_bounds(datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC), "America/Los_Angeles")
    assert winter.bucket_start == datetime(2027, 1, 15, 8, 0, 0, tzinfo=UTC)
    assert winter.bucket_end == datetime(2027, 1, 16, 8, 0, 0, tzinfo=UTC)
    assert (winter.bucket_end - winter.bucket_start) == timedelta(hours=24)

    # Spring DST forward in America/Los_Angeles (2027-03-14): 23-hour day (08:00Z -> 07:00Z)
    spring = compute_calendar_day_bounds(datetime(2027, 3, 14, 15, 0, 0, tzinfo=UTC), "America/Los_Angeles")
    assert spring.bucket_start == datetime(2027, 3, 14, 8, 0, 0, tzinfo=UTC)
    assert spring.bucket_end == datetime(2027, 3, 15, 7, 0, 0, tzinfo=UTC)
    assert (spring.bucket_end - spring.bucket_start) == timedelta(hours=23)

    # Autumn DST fall-back in America/Los_Angeles (2027-11-07): 25-hour day (07:00Z -> 08:00Z)
    autumn = compute_calendar_day_bounds(datetime(2027, 11, 7, 15, 0, 0, tzinfo=UTC), "America/Los_Angeles")
    assert autumn.bucket_start == datetime(2027, 11, 7, 7, 0, 0, tzinfo=UTC)
    assert autumn.bucket_end == datetime(2027, 11, 8, 8, 0, 0, tzinfo=UTC)
    assert (autumn.bucket_end - autumn.bucket_start) == timedelta(hours=25)

    # Exact midnight boundary [bucket_start, bucket_end)
    just_before = compute_calendar_day_bounds(datetime(2027, 1, 31, 7, 59, 59, tzinfo=UTC), "America/Los_Angeles")
    exact_mid = compute_calendar_day_bounds(datetime(2027, 1, 31, 8, 0, 0, tzinfo=UTC), "America/Los_Angeles")
    assert just_before.bucket_end == exact_mid.bucket_start

    # Year rollover in Pacific Time (2027-12-31 23:30 PST = 2028-01-01 07:30Z)
    year_end = compute_calendar_day_bounds(datetime(2028, 1, 1, 7, 30, 0, tzinfo=UTC), "America/Los_Angeles")
    assert year_end.bucket_start == datetime(2027, 12, 31, 8, 0, 0, tzinfo=UTC)
    assert year_end.bucket_end == datetime(2028, 1, 1, 8, 0, 0, tzinfo=UTC)

    # Leap day (2028-02-29 in Pacific Time)
    leap = compute_calendar_day_bounds(datetime(2028, 2, 29, 12, 0, 0, tzinfo=UTC), "America/Los_Angeles")
    assert leap.bucket_start == datetime(2028, 2, 29, 8, 0, 0, tzinfo=UTC)
    assert leap.bucket_end == datetime(2028, 3, 1, 8, 0, 0, tzinfo=UTC)


def test_calendar_midnight_rollover_pre_and_post_dispatch() -> None:
    """Pre-dispatch rollover revalidates Day 2 (or releases if full); post-midnight confirm stays in Day 1."""
    engine, factory = _create_sqlite_quota_factory()
    # 2027-01-16 07:59:50Z == 2027-01-15 23:59:50 PST (10s before midnight PT)
    before_midnight = datetime(2027, 1, 16, 7, 59, 50, tzinfo=UTC)
    after_midnight = datetime(2027, 1, 16, 8, 0, 10, tzinfo=UTC)
    clock = [before_midnight]
    registry = QuotaPolicyRegistry(
        (
            _synthetic_gemini_policy(
                global_rpd=2,
                global_rpd_margin=0,
                global_rpd_channel_cap=None,
                model_a_rpm=10,
                model_a_rpd=2,
            ),
        )
    )
    svc = QuotaService(registry, now_fn=lambda: clock[0])
    mandatory = (
        MetricUsageRequest(ApiUsageMetric.RPD, 1),
        MetricUsageRequest(ApiUsageMetric.RPM, 1),
        MetricUsageRequest(ApiUsageMetric.TPM, 100),
    )
    try:
        with factory() as db:
            # 1. Dispatched BEFORE midnight, confirmed AFTER midnight -> stays charged to Day 1!
            pa_day1 = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-day1",
                    physical_attempt_id=pa_day1,
                    request_key="rk-day1",
                    requested_metrics=mandatory,
                ),
            )
            svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_day1,
                    request_key="rk-day1",
                ),
            )

            # 2. Reserved BEFORE midnight (Day 1), dispatched AFTER midnight (Day 2) -> rolls over to Day 2!
            pa_roll = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-roll",
                    physical_attempt_id=pa_roll,
                    request_key="rk-roll",
                    requested_metrics=mandatory,
                ),
            )

            # 3. Also reserve a second rollover attempt that will collide with an exhausted Day 2!
            clock[0] = after_midnight
            # Confirm Day 1 call after midnight -> bucket_start MUST stay Day 1 (2027-01-15 08:00Z)!
            conf_day1 = svc.confirm_quota(
                db,
                ConfirmQuotaCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_day1,
                    request_key="rk-day1",
                    provider_status_code=200,
                ),
            )
            rpd_day1 = next(r for r in conf_day1.rows if r.metric == "rpd")
            assert rpd_day1.bucket_start == datetime(2027, 1, 15, 8, 0, 0, tzinfo=UTC)

            # Dispatch pa_roll after midnight -> rolls over to Day 2 (2027-01-16 08:00Z)!
            disp_roll = svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_roll,
                    request_key="rk-roll",
                ),
            )
            assert disp_roll.rolled_over_bucket is True
            rpd_roll = next(r for r in disp_roll.rows if r.metric == "rpd")
            assert rpd_roll.bucket_start == datetime(2027, 1, 16, 8, 0, 0, tzinfo=UTC)

            # Fill remaining Day 2 slot (1/2 used by pa_roll -> reserve 1 more -> Day 2 full = 2/2)
            clock[0] = before_midnight
            pa_roll_blocked = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-roll-blocked",
                    physical_attempt_id=pa_roll_blocked,
                    request_key="rk-roll-blocked",
                    requested_metrics=mandatory,
                ),
            )
            clock[0] = after_midnight
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-day2-fill",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="rk-day2-fill",
                    requested_metrics=mandatory,
                ),
            )
            # Now Day 2 is 2/2 full; dispatching pa_roll_blocked across midnight MUST release & raise!
            with pytest.raises(QuotaExhaustedError) as roll_exc:
                svc.mark_dispatching(
                    db,
                    MarkDispatchingCommand(
                        provider="gemini",
                        quota_scope="gemini_test_project",
                        physical_attempt_id=pa_roll_blocked,
                        request_key="rk-roll-blocked",
                    ),
                )
            assert roll_exc.value.persisted_state == ApiUsageState.RELEASED.value
            rows_blocked = list(
                db.scalars(select(ApiUsage).where(ApiUsage.request_key == "rk-roll-blocked"))
            )
            assert len(rows_blocked) == 3
            assert all(r.state == ApiUsageState.RELEASED.value for r in rows_blocked)
            assert all(r.dispatched_at is None for r in rows_blocked)
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# D. Exhaustive 6-State Lifecycle, Actual > Estimate, Unknown & Stale Reconciliation
# ---------------------------------------------------------------------------


def test_exhaustive_six_state_transition_matrix() -> None:
    """Every allowed transition succeeds and every unauthorized pair raises QuotaStateTransitionError."""
    all_states = [s.value for s in ApiUsageState]
    for src in all_states:
        for dst in all_states:
            if dst in ALLOWED_QUOTA_TRANSITIONS[src]:
                validate_quota_transition(src, dst)
            else:
                with pytest.raises(QuotaStateTransitionError):
                    validate_quota_transition(src, dst)


def test_lifecycle_release_expiry_confirm_unknown_and_stale_reconciliation() -> None:
    """Covers release, expiry commit, duplicate dispatch rejection, actual>estimate, zero units, and sweep."""
    engine, factory = _create_sqlite_quota_factory()
    t0 = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)
    clock = [t0]
    registry = QuotaPolicyRegistry(
        (
            _synthetic_gemini_policy(
                global_rpd=20,
                global_rpd_margin=0,
                global_rpd_channel_cap=None,
                model_a_rpd=20,
                model_a_rpm=20,
                model_a_tpm=5_000,
                reservation_ttl_seconds=60,
                stale_dispatch_timeout_seconds=90,
            ),
        )
    )
    svc = QuotaService(registry, now_fn=lambda: clock[0])

    def _m(tpm: int) -> tuple[MetricUsageRequest, ...]:
        return (
            MetricUsageRequest(ApiUsageMetric.RPD, 1),
            MetricUsageRequest(ApiUsageMetric.RPM, 1),
            MetricUsageRequest(ApiUsageMetric.TPM, tpm),
        )

    try:
        with factory() as db:
            # 1. Pre-dispatch release returns capacity and is idempotent; cannot confirm released row
            pa_rel = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-rel",
                    physical_attempt_id=pa_rel,
                    request_key="rk-rel",
                    requested_metrics=_m(4_000),
                ),
            )
            r1 = svc.release_quota_before_dispatch(
                db,
                ReleaseQuotaCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_rel,
                    request_key="rk-rel",
                    reason="cancelled_pre_send",
                ),
            )
            assert r1.released_count == 3 and r1.already_released is False
            r2 = svc.release_quota_before_dispatch(
                db,
                ReleaseQuotaCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_rel,
                    request_key="rk-rel",
                ),
            )
            assert r2.already_released is True

            # 2. Pre-dispatch expiry in mark_dispatching durably commits 'expired'
            pa_exp = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-exp",
                    physical_attempt_id=pa_exp,
                    request_key="rk-exp",
                    requested_metrics=_m(1_000),
                ),
            )
            clock[0] = t0 + timedelta(seconds=61)
            with pytest.raises(QuotaReservationExpiredError):
                svc.mark_dispatching(
                    db,
                    MarkDispatchingCommand(
                        provider="gemini",
                        quota_scope="gemini_test_project",
                        physical_attempt_id=pa_exp,
                        request_key="rk-exp",
                    ),
                )
            rows_exp = list(db.scalars(select(ApiUsage).where(ApiUsage.request_key == "rk-exp")))
            assert len(rows_exp) == 3
            assert all(r.state == ApiUsageState.EXPIRED.value for r in rows_exp)
            assert all(r.dispatched_at is None for r in rows_exp)

            # 3. Actual confirmed units ABOVE estimate (2750 > 1000), duplicate dispatch forbidden,
            #    idempotent confirmation, conflicting confirmation rejected, cannot release dispatched!
            pa_over = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-over",
                    physical_attempt_id=pa_over,
                    request_key="rk-over",
                    requested_metrics=_m(1_000),
                ),
            )
            svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_over,
                    request_key="rk-over",
                ),
            )
            # Duplicate mark_dispatching MUST fail closed (never authorize a 2nd HTTP call!)
            with pytest.raises(QuotaStateTransitionError):
                svc.mark_dispatching(
                    db,
                    MarkDispatchingCommand(
                        provider="gemini",
                        quota_scope="gemini_test_project",
                        physical_attempt_id=pa_over,
                        request_key="rk-over",
                    ),
                )
            # Releasing a dispatched reservation MUST fail closed!
            with pytest.raises(QuotaStateTransitionError):
                svc.release_quota_before_dispatch(
                    db,
                    ReleaseQuotaCommand(
                        provider="gemini",
                        quota_scope="gemini_test_project",
                        physical_attempt_id=pa_over,
                        request_key="rk-over",
                    ),
                )
            conf1 = svc.confirm_quota(
                db,
                ConfirmQuotaCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_over,
                    request_key="rk-over",
                    actual_units_by_metric={ApiUsageMetric.TPM: 2_750},
                    provider_status_code=200,
                ),
            )
            assert conf1.idempotent_replay is False
            tpm_row = next(r for r in conf1.rows if r.metric == "tpm")
            assert tpm_row.units_confirmed == 2_750

            # Repeated identical confirm is idempotent
            conf2 = svc.confirm_quota(
                db,
                ConfirmQuotaCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_over,
                    request_key="rk-over",
                    actual_units_by_metric={ApiUsageMetric.TPM: 2_750},
                    provider_status_code=200,
                ),
            )
            assert conf2.idempotent_replay is True

            # Conflicting repeat confirm rejected
            with pytest.raises(QuotaConfirmationConflictError):
                svc.confirm_quota(
                    db,
                    ConfirmQuotaCommand(
                        provider="gemini",
                        quota_scope="gemini_test_project",
                        physical_attempt_id=pa_over,
                        request_key="rk-over",
                        actual_units_by_metric={ApiUsageMetric.TPM: 3_000},
                        provider_status_code=200,
                    ),
                )

            # 4. Zero confirmed units + unknown -> late confirmation (e.g. after job lease loss)
            pa_unk = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-unk",
                    physical_attempt_id=pa_unk,
                    request_key="rk-unk",
                    requested_metrics=_m(1_000),
                ),
            )
            svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_unk,
                    request_key="rk-unk",
                ),
            )
            unk = svc.mark_quota_unknown(
                db,
                MarkQuotaUnknownCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_unk,
                    request_key="rk-unk",
                    failure_code="provider_timeout",
                ),
            )
            assert unk.unknown_count == 3
            avail_while_unk = svc.calculate_available_capacity(
                db,
                provider="gemini",
                model_id="synth-flash-a",
                metric=ApiUsageMetric.TPM,
            )
            assert avail_while_unk.units_confirmed == 2_750
            assert avail_while_unk.units_unknown == 1_000
            assert avail_while_unk.remaining_estimated == 1_250

            # Late confirmation of unknown with 0 actual units (e.g. 400 error returned 0 tokens)
            late_conf = svc.confirm_quota(
                db,
                ConfirmQuotaCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_unk,
                    request_key="rk-unk",
                    actual_units_by_metric={ApiUsageMetric.TPM: 0},
                    provider_status_code=400,
                    failure_code="invalid_request",
                ),
            )
            late_tpm = next(r for r in late_conf.rows if r.metric == "tpm")
            assert late_tpm.units_confirmed == 0

            # 5. Stale reconciliation sweep: expires stale reserved AND marks stale dispatching unknown
            clock[0] = t0 + timedelta(seconds=300)
            pa_stale_res = uuid.uuid4()
            pa_stale_disp = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-sr",
                    physical_attempt_id=pa_stale_res,
                    request_key="rk-stale-res",
                    requested_metrics=_m(500),
                ),
            )
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-sd",
                    physical_attempt_id=pa_stale_disp,
                    request_key="rk-stale-disp",
                    requested_metrics=_m(700),
                ),
            )
            svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa_stale_disp,
                    request_key="rk-stale-disp",
                ),
            )

            clock[0] = t0 + timedelta(seconds=420)  # +120s > 60s TTL & > 90s stale dispatch timeout
            sweep = svc.reconcile_stale_reservations(
                db,
                provider="gemini",
                quota_scope="gemini_test_project",
            )
            assert sweep.expired_reserved_count == 3
            assert sweep.unknown_dispatching_count == 3
            assert sweep.expired_attempts_count == 1
            assert sweep.unknown_attempts_count == 1
            rows_sr = list(db.scalars(select(ApiUsage).where(ApiUsage.request_key == "rk-stale-res")))
            rows_sd = list(db.scalars(select(ApiUsage).where(ApiUsage.request_key == "rk-stale-disp")))
            assert len(rows_sr) == 3 and all(r.state == ApiUsageState.EXPIRED.value for r in rows_sr)
            assert len(rows_sd) == 3 and all(r.state == ApiUsageState.UNKNOWN.value for r in rows_sd)
            assert all(r.dispatched_at is not None for r in rows_sd)

            # Unknown reservation lookup raises clean error
            with pytest.raises(QuotaReservationNotFoundError):
                svc.confirm_quota(
                    db,
                    ConfirmQuotaCommand(
                        provider="gemini",
                        quota_scope="gemini_test_project",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="does-not-exist",
                    ),
                )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# E. Provider Errors, Retry-After, Backoff, Durable Cooldowns & HTTP 402
# ---------------------------------------------------------------------------


def test_retry_after_parsing_and_bounded_backoff_decisions() -> None:
    """Retry-After supports delta seconds, HTTP-date, past dates, invalid values, and clamping."""
    now = datetime(2027, 1, 15, 12, 0, 0, tzinfo=UTC)

    p_num = parse_retry_after("90", now_utc=now)
    assert p_num.valid is True and p_num.wait_seconds == 90 and p_num.source == "delta_seconds"

    p_date = parse_retry_after("Fri, 15 Jan 2027 12:02:30 GMT", now_utc=now)
    assert p_date.valid is True and p_date.wait_seconds == 150 and p_date.source == "http_date"

    p_past = parse_retry_after("Fri, 15 Jan 2027 11:55:00 GMT", now_utc=now)
    assert p_past.valid is True and p_past.wait_seconds == 0 and p_past.was_past_date is True

    p_bad = parse_retry_after("not-a-valid-header", now_utc=now)
    assert p_bad.valid is False and p_bad.wait_seconds is None and p_bad.source == "invalid"

    p_clamp = parse_retry_after("9999999", now_utc=now, max_wait_seconds=3600)
    assert p_clamp.valid is True and p_clamp.wait_seconds == 3600 and p_clamp.was_clamped is True

    # Never retries earlier than provider Retry-After; long wait sets should_defer=True
    dec = compute_backoff_delay(
        attempt_number=1,
        base_delay_seconds=15,
        max_delay_seconds=900,
        max_retries=3,
        now_utc=now,
        retry_after_header="300",
        defer_threshold_seconds=120,
        jitter_fn=lambda lo, _hi: lo,
    )
    assert dec.should_retry is True
    assert dec.delay_seconds == 300
    assert dec.should_defer is True

    # Exceeding max_retries stops retrying
    dec_stop = compute_backoff_delay(
        attempt_number=4,
        base_delay_seconds=15,
        max_delay_seconds=900,
        max_retries=3,
        now_utc=now,
    )
    assert dec_stop.should_retry is False and dec_stop.delay_seconds is None


def test_provider_errors_durable_cooldown_402_blocking_and_snapshot_visibility() -> None:
    """HTTP 429/503 cooldowns & HTTP 402 fail-closed blocks persist across sessions and surface in snapshots."""
    engine, factory = _create_sqlite_quota_factory()
    t0 = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)
    clock = [t0]
    registry = QuotaPolicyRegistry((_synthetic_gemini_policy(global_rpd_channel_cap=None),))
    svc = QuotaService(registry, now_fn=lambda: clock[0], jitter_fn=lambda lo, _hi: lo)
    try:
        # Pure error policy evaluation (429, 503, 402, timeout, connection, missing receipt)
        d429 = svc.handle_provider_error(
            provider="gemini",
            http_status_code=429,
            retry_after_header="180",
            attempt_number=1,
        )
        assert d429.retryable is True and d429.cooldown_seconds == 180 and d429.should_defer is True

        d503 = svc.handle_provider_error(
            provider="gemini",
            http_status_code=503,
            retry_after_header=None,
            attempt_number=1,
        )
        assert d503.retryable is True and d503.cooldown_seconds == 30

        d402 = svc.handle_provider_error(
            provider="gemini",
            http_status_code=402,
            attempt_number=1,
        )
        assert d402.billing_required_blocked is True and d402.retryable is False
        assert d402.failure_code == "billing_required_blocked"

        d_to = svc.handle_provider_error(
            provider="gemini", http_status_code=None, is_timeout=True
        )
        assert d_to.retryable is True and d_to.failure_code == "provider_timeout"

        d_rec = svc.handle_provider_error(
            provider="gemini", http_status_code=200, missing_usage_receipt=True
        )
        assert d_rec.retryable is False and d_rec.failure_code == "missing_usage_receipt"

        # Record durable 429 cooldown in Session 1 -> visible from independent Session 2!
        with factory() as db1:
            svc.record_provider_cooldown(
                db1,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    http_status_code=429,
                    retry_after_header="120",
                    reason="rate_limited",
                ),
            )
        with factory() as db2:
            elig = svc.evaluate_provider_eligibility(
                db2, provider="gemini", model_id="synth-flash-a"
            )
            assert elig.eligible is False and elig.status == "cooldown"
            assert elig.retry_after_seconds == 120

            with pytest.raises(ProviderCooldownActiveError):
                svc.reserve_quota(
                    db2,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="synth-flash-a",
                        logical_operation_id="op-cd",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-cd",
                        requested_metrics=(
                            MetricUsageRequest(ApiUsageMetric.RPD, 1),
                            MetricUsageRequest(ApiUsageMetric.RPM, 1),
                            MetricUsageRequest(ApiUsageMetric.TPM, 100),
                        ),
                    ),
                )

            # Verify read-only snapshot exposes local_estimate + disclaimer + cooldown state
            snap = svc.get_quota_snapshot(db2, provider="gemini", model_id="synth-flash-a")
            assert snap.tracking_basis == "local_estimate"
            assert snap.disclaimer == QUOTA_LOCAL_ESTIMATE_DISCLAIMER
            assert snap.eligibility.status == "cooldown"
            assert len(snap.buckets) >= 3

        # After cooldown elapses, provider becomes eligible again
        clock[0] = t0 + timedelta(seconds=121)
        with factory() as db3:
            assert svc.evaluate_provider_eligibility(
                db3, provider="gemini", model_id="synth-flash-a"
            ).eligible is True

            # Record HTTP 402 billing block -> blocks ALL models until explicit operator clear!
            svc.record_provider_cooldown(
                db3,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    http_status_code=402,
                ),
            )
        with factory() as db4:
            with pytest.raises(ProviderBillingBlockedError):
                svc.reserve_quota(
                    db4,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="synth-flash-b",
                        logical_operation_id="op-402",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-402",
                        requested_metrics=(
                            MetricUsageRequest(ApiUsageMetric.RPD, 1),
                            MetricUsageRequest(ApiUsageMetric.RPM, 1),
                        ),
                    ),
                )
            # Explicit clear re-enables
            svc.clear_provider_block(
                db4,
                provider="gemini",
                quota_scope="gemini_test_project",
                reason="verified_free_project_config",
            )
            assert svc.evaluate_provider_eligibility(
                db4, provider="gemini", model_id="synth-flash-b"
            ).eligible is True
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# F. Lock Determinism & FastAPI-Independent Import Boundary
# ---------------------------------------------------------------------------


def test_advisory_lock_keys_are_deterministic_and_order_independent() -> None:
    """Lock keys are deterministic, order-independent, and date-independent across midnight."""
    t_rpm = rolling_lock_target(provider="gemini", model_id="m1", quota_scope="s1", metric="rpm")
    t_rpd = calendar_lock_target(provider="gemini", model_id="", quota_scope="s1", metric="rpd")
    t_tpm = rolling_lock_target(provider="gemini", model_id="m1", quota_scope="s1", metric="tpm")
    t_pa = physical_attempt_lock_target(
        provider="gemini", quota_scope="s1", physical_attempt_id=uuid.UUID(int=1)
    )
    t_rk = request_key_lock_target(provider="gemini", quota_scope="s1", request_key="rk-1")

    keys_forward = sorted_unique_lock_keys([t_rpm, t_rpd, t_tpm, t_pa, t_rk, t_rpm])
    keys_reverse = sorted_unique_lock_keys([t_rk, t_pa, t_tpm, t_rpd, t_rpm])
    assert keys_forward == keys_reverse
    assert len(keys_forward) == 5
    assert all(-(1 << 63) <= k < (1 << 63) for k in keys_forward)
    assert t_rpd.lock_bucket == "calendar"


def test_quotas_package_imports_without_fastapi_auth_or_backend_settings() -> None:
    """Importing app.quotas never imports FastAPI, auth, API routes, or backend settings."""
    code = (
        "import sys\n"
        "import app.quotas\n"
        "from app.quotas import QuotaPolicyRegistry, QuotaService\n"
        "forbidden = ('fastapi', 'starlette', 'uvicorn', 'argon2', 'cryptography', "
        "'app.auth', 'app.api', 'app.core.config', 'app.main')\n"
        "loaded = [m for m in sys.modules if any(m == f or m.startswith(f + '.') for f in forbidden)]\n"
        "assert not loaded, f'Forbidden modules imported: {loaded}'\n"
        "print('QUOTAS_CLEAN_IMPORT_OK')\n"
    )
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k in {"PATH", "SYSTEMROOT", "PATHEXT", "TMP", "TEMP", "PYTHONUTF8", "VIRTUAL_ENV"}
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=BACKEND_DIR,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "QUOTAS_CLEAN_IMPORT_OK" in proc.stdout


def test_quota_reconciliation_survives_lost_job_lease_and_caller_owned_rollback() -> None:
    """Quota confirmation succeeds independently of job lease loss; auto_commit=False respects rollback."""
    engine, factory = _create_sqlite_quota_factory()
    now = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)
    registry = QuotaPolicyRegistry((_synthetic_gemini_policy(model_a_tpm=5_000),))
    svc = QuotaService(registry, now_fn=lambda: now)
    svc_manual = QuotaService(registry, now_fn=lambda: now, auto_commit=False)
    try:
        with factory() as db:
            (ch1,) = _seed_channels(db, count=1)
            job_id = uuid.uuid4()
            attempt_id = uuid.uuid4()
            db.execute(
                text("INSERT INTO jobs (id, channel_id, status) VALUES (:j, :c, 'running')"),
                {"j": job_id.hex, "c": ch1.hex},
            )
            db.execute(
                text("INSERT INTO job_attempts (id, job_id, status) VALUES (:a, :j, 'running')"),
                {"a": attempt_id.hex, "j": job_id.hex},
            )
            db.commit()

            pa = uuid.uuid4()
            mandatory = (
                MetricUsageRequest(ApiUsageMetric.RPD, 1),
                MetricUsageRequest(ApiUsageMetric.RPM, 1),
                MetricUsageRequest(ApiUsageMetric.TPM, 1_000),
            )
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-lease-loss",
                    physical_attempt_id=pa,
                    request_key="rk-lease-loss",
                    channel_id=ch1,
                    job_id=job_id,
                    job_attempt_id=attempt_id,
                    requested_metrics=mandatory,
                ),
            )
            svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa,
                    request_key="rk-lease-loss",
                ),
            )
            # Simulate job lease expiration / recovery marking job failed before provider returns
            db.execute(text("UPDATE jobs SET status = 'failed' WHERE id = :j"), {"j": job_id.hex})
            db.execute(
                text("UPDATE job_attempts SET status = 'lease_expired' WHERE id = :a"),
                {"a": attempt_id.hex},
            )
            db.commit()

            # Confirming real external consumption STILL succeeds despite lost job lease!
            conf = svc.confirm_quota(
                db,
                ConfirmQuotaCommand(
                    provider="gemini",
                    quota_scope="gemini_test_project",
                    physical_attempt_id=pa,
                    request_key="rk-lease-loss",
                    actual_units_by_metric={ApiUsageMetric.TPM: 1_250},
                    provider_status_code=200,
                ),
            )
            assert len(conf.rows) == 3
            assert all(r.state == ApiUsageState.CONFIRMED.value for r in conf.rows)
            tpm_row = next(r for r in conf.rows if r.metric == "tpm")
            assert tpm_row.units_confirmed == 1_250

            # auto_commit=False flushes inside caller's transaction so rollback leaves zero rows
            pa_rb = uuid.uuid4()
            svc_manual.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-rb",
                    physical_attempt_id=pa_rb,
                    request_key="rk-rb",
                    channel_id=ch1,
                    requested_metrics=(
                        MetricUsageRequest(ApiUsageMetric.RPD, 1),
                        MetricUsageRequest(ApiUsageMetric.RPM, 1),
                        MetricUsageRequest(ApiUsageMetric.TPM, 500),
                    ),
                ),
            )
            db.rollback()
            assert (
                db.execute(select(ApiUsage).where(ApiUsage.request_key == "rk-rb"))
                .scalars()
                .all()
                == []
            )
    finally:
        engine.dispose()


def test_command_input_validation_rejects_malformed_requests() -> None:
    """Malformed request keys, negative units, duplicate metrics, and invalid statuses fail closed."""
    with pytest.raises(QuotaValidationError):
        MetricUsageRequest(ApiUsageMetric.RPM, -1)

    with pytest.raises(QuotaValidationError):
        ReserveQuotaCommand(
            provider="gemini",
            logical_operation_id="op",
            physical_attempt_id=uuid.uuid4(),
            request_key="has whitespace",
            requested_metrics=(MetricUsageRequest(ApiUsageMetric.RPM, 1),),
        )

    with pytest.raises(QuotaValidationError):
        ReserveQuotaCommand(
            provider="gemini",
            logical_operation_id="op",
            physical_attempt_id=uuid.uuid4(),
            request_key="rk-dup",
            requested_metrics=(
                MetricUsageRequest(ApiUsageMetric.RPM, 1),
                MetricUsageRequest(ApiUsageMetric.RPM, 1),
            ),
        )

    with pytest.raises(QuotaValidationError):
        ConfirmQuotaCommand(
            provider="gemini",
            quota_scope="proj",
            physical_attempt_id=uuid.uuid4(),
            request_key="rk",
            provider_status_code=999,
        )


# VF-049A independent review regressions

_V49_NOW = datetime(2027, 1, 15, 18, 0, tzinfo=UTC)
_V49_SCOPE = "gemini_test_project"
_V49_MODEL = "synth-flash-a"


def _v49_request(
    key: str,
    attempt: uuid.UUID,
) -> ReserveQuotaCommand:
    return ReserveQuotaCommand(
        provider="gemini",
        model_id=_V49_MODEL,
        logical_operation_id="vf49-operation",
        physical_attempt_id=attempt,
        request_key=key,
        requested_metrics=(
            MetricUsageRequest(ApiUsageMetric.RPD, 1),
            MetricUsageRequest(ApiUsageMetric.RPM, 1),
            MetricUsageRequest(ApiUsageMetric.TPM, 30),
        ),
    )


def _v49_marker(
    cmd: ReserveQuotaCommand,
) -> MarkDispatchingCommand:
    return MarkDispatchingCommand(
        provider=cmd.provider,
        quota_scope=_V49_SCOPE,
        request_key=cmd.request_key,
        physical_attempt_id=cmd.physical_attempt_id,
    )


def _v49_registry() -> QuotaPolicyRegistry:
    return QuotaPolicyRegistry(
        (_synthetic_gemini_policy(
            global_rpd_channel_cap=None
        ),)
    )


def test_v49_marker_requires_owned_commit() -> None:
    engine, factory = _create_sqlite_quota_factory()

    try:
        with factory() as db:
            reg = _v49_registry()
            cmd = _v49_request("manual", uuid.uuid4())

            QuotaService(
                reg,
                now_fn=lambda: _V49_NOW,
            ).reserve_quota(db, cmd)

            manual = QuotaService(
                reg,
                now_fn=lambda: _V49_NOW,
                auto_commit=False,
            )

            with pytest.raises(
                (
                    QuotaConfigurationError,
                    QuotaStateTransitionError,
                )
            ):
                manual.mark_dispatching(
                    db,
                    _v49_marker(cmd),
                )

            db.rollback()

            assert set(
                db.scalars(select(ApiUsage.state))
            ) == {"reserved"}

    finally:
        engine.dispose()


@pytest.mark.parametrize("dispatched", [False, True])
def test_v49_sweep_never_splits_attempt(
    dispatched: bool,
) -> None:
    engine, factory = _create_sqlite_quota_factory()
    now = [_V49_NOW]

    try:
        with factory() as db:
            svc = QuotaService(
                _v49_registry(),
                now_fn=lambda: now[0],
            )

            cmd = _v49_request("batch", uuid.uuid4())

            svc.reserve_quota(db, cmd)

            if dispatched:
                svc.mark_dispatching(
                    db,
                    _v49_marker(cmd),
                )

            now[0] += timedelta(minutes=5)

            svc.reconcile_stale_reservations(
                db,
                provider="gemini",
                batch_size=1,
            )

            states = list(
                db.scalars(select(ApiUsage.state))
            )

            assert len(states) == 3

            assert set(states) == (
                {"unknown"}
                if dispatched
                else {"expired"}
            )

    finally:
        engine.dispose()


def test_v49_402_from_one_model_blocks_sibling() -> None:
    engine, factory = _create_sqlite_quota_factory()

    try:
        with factory() as db:
            svc = QuotaService(
                _v49_registry(),
                now_fn=lambda: _V49_NOW,
            )

            svc.record_provider_cooldown(
                db,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    model_id=_V49_MODEL,
                    http_status_code=402,
                ),
            )

        with factory() as db:
            other = QuotaService(
                _v49_registry(),
                now_fn=lambda: _V49_NOW,
            )

            decision = other.evaluate_provider_eligibility(
                db,
                provider="gemini",
                model_id="synth-flash-b",
            )

            assert decision.billing_required_blocked
            assert not decision.eligible

    finally:
        engine.dispose()


@pytest.mark.parametrize("status", [429, 503])
def test_v49_long_retry_after_survives_restart(
    status: int,
) -> None:
    engine, factory = _create_sqlite_quota_factory()

    try:
        with factory() as db:
            svc = QuotaService(
                _v49_registry(),
                now_fn=lambda: _V49_NOW,
            )

            svc.record_provider_cooldown(
                db,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    http_status_code=status,
                    retry_after_header="172800",
                ),
            )

        with factory() as db:
            other = QuotaService(
                _v49_registry(),
                now_fn=lambda: (
                    _V49_NOW + timedelta(hours=25)
                ),
            )

            assert not other.evaluate_provider_eligibility(
                db,
                provider="gemini",
                model_id=_V49_MODEL,
            ).eligible

    finally:
        engine.dispose()


def test_v49_request_count_cannot_be_zero() -> None:
    with pytest.raises(QuotaValidationError):
        MetricUsageRequest(ApiUsageMetric.RPD, 0)


def test_v49_physical_id_cannot_be_rekeyed() -> None:
    engine, factory = _create_sqlite_quota_factory()

    try:
        with factory() as db:
            svc = QuotaService(
                _v49_registry(),
                now_fn=lambda: _V49_NOW,
            )

            pa = uuid.uuid4()

            svc.reserve_quota(
                db,
                _v49_request("rk-first", pa),
            )

            with pytest.raises(
                QuotaIdempotencyConflictError
            ):
                svc.reserve_quota(
                    db,
                    _v49_request("rk-second", pa),
                )

            assert len(
                list(db.scalars(select(ApiUsage.id)))
            ) == 3

    finally:
        engine.dispose()


def test_v49_default_session_releases_connection_after_marker() -> None:
    engine, factory = _create_sqlite_quota_factory()

    try:
        svc = QuotaService(
            _v49_registry(),
            now_fn=lambda: _V49_NOW,
        )

        cmd = _v49_request(
            "expire-on-commit",
            uuid.uuid4(),
        )

        with factory() as db:
            svc.reserve_quota(db, cmd)

        with Session(
            engine,
            expire_on_commit=True,
        ) as db:
            svc.mark_dispatching(
                db,
                _v49_marker(cmd),
            )

            assert not db.in_transaction()

    finally:
        engine.dispose()


def test_v49_reason_rejects_or_redacts_free_text() -> None:
    from app.quotas.contracts import sanitize_failure_code

    try:
        code = sanitize_failure_code(
            "https://example.invalid/?key=DUMMY contains spaces"
        )
    except QuotaValidationError:
        return

    assert code is None or code in {
        "invalid_reason",
        "unknown",
        "provider_error",
    }


def test_v49_shorter_cooldown_does_not_reduce_active_wait() -> None:
    engine, factory = _create_sqlite_quota_factory()

    try:
        svc = QuotaService(
            _v49_registry(),
            now_fn=lambda: _V49_NOW,
        )

        with factory() as db:
            for seconds in ("1800", "60"):
                svc.record_provider_cooldown(
                    db,
                    RecordProviderCooldownCommand(
                        provider="gemini",
                        quota_scope=_V49_SCOPE,
                        http_status_code=429,
                        retry_after_header=seconds,
                    ),
                )

            state = svc.evaluate_provider_eligibility(
                db,
                provider="gemini",
            )

            assert not state.eligible
            assert state.retry_after_seconds == 1800

    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# G. Comprehensive VF-049A Hardening Regression Tests (Defects 01-09 & Section 14)
# ---------------------------------------------------------------------------


def test_vf049a_defect01_mandatory_dimensions_zero_budget_and_policy_change_before_dispatch() -> None:
    """Defect 01: Zero-budget bypasses, omitted mandatory metrics/channel/model, and policy tightening fail closed."""
    engine, factory = _create_sqlite_quota_factory()
    t0 = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)

    zero_global_registry = QuotaPolicyRegistry(
        (
            _synthetic_gemini_policy(
                global_rpd=0,
                global_rpd_margin=0,
                global_rpd_channel_cap=None,
                model_a_rpm=5,
                model_a_tpm=10_000,
                model_a_rpd=5,
            ),
        )
    )
    svc_zero = QuotaService(zero_global_registry, now_fn=lambda: t0)

    optional_metric_registry = QuotaPolicyRegistry(
        (
            ProviderQuotaPolicy(
                provider="gemini",
                quota_scope="gemini_opt_scope",
                enabled=True,
                free_tier_eligible=True,
                free_tier_only=True,
                global_limits=(
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.RPD,
                        limit=10,
                        window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                        reset_timezone="America/Los_Angeles",
                        required=True,
                    ),
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.SEARCH_CALLS_DAY,
                        limit=5,
                        window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                        reset_timezone="America/Los_Angeles",
                        required=False,  # optional endpoint-only metric
                    ),
                ),
                models=(
                    ModelQuotaPolicy(
                        model_id="synth-flash-a",
                        enabled=True,
                        free_tier_eligible=True,
                        limits=(
                            MetricLimitPolicy(
                                metric=ApiUsageMetric.RPM,
                                limit=5,
                                window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                                window_seconds=60,
                                required=True,
                            ),
                        ),
                    ),
                ),
            ),
        )
    )
    svc_opt = QuotaService(optional_metric_registry, now_fn=lambda: t0)

    try:
        with factory() as db:
            # 1. Omitting mandatory global RPD on zero-budget provider raises QuotaValidationError
            with pytest.raises(QuotaValidationError):
                svc_zero.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="synth-flash-a",
                        logical_operation_id="op-omit-rpd",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-omit-rpd",
                        requested_metrics=(
                            MetricUsageRequest(ApiUsageMetric.RPM, 1),
                            MetricUsageRequest(ApiUsageMetric.TPM, 100),
                        ),
                    ),
                )
            # 2. Supplying RPD=1 against global RPD=0 raises QuotaExhaustedError (zero rows persisted)
            with pytest.raises(QuotaExhaustedError):
                svc_zero.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="synth-flash-a",
                        logical_operation_id="op-zero-rpd",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-zero-rpd",
                        requested_metrics=(
                            MetricUsageRequest(ApiUsageMetric.RPD, 1),
                            MetricUsageRequest(ApiUsageMetric.RPM, 1),
                            MetricUsageRequest(ApiUsageMetric.TPM, 100),
                        ),
                    ),
                )
            assert list(db.scalars(select(ApiUsage.id))) == []

            # 3. Missing mandatory model metric (TPM omitted) rejected
            svc_norm = QuotaService(
                QuotaPolicyRegistry((_synthetic_gemini_policy(global_rpd_channel_cap=2),)),
                now_fn=lambda: t0,
            )
            (ch1,) = _seed_channels(db, count=1)
            with pytest.raises(QuotaValidationError):
                svc_norm.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="synth-flash-a",
                        logical_operation_id="op-miss-tpm",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-miss-tpm",
                        channel_id=ch1,
                        requested_metrics=(
                            MetricUsageRequest(ApiUsageMetric.RPD, 1),
                            MetricUsageRequest(ApiUsageMetric.RPM, 1),
                        ),
                    ),
                )

            # 4. Missing channel_id when channel_fairness_cap is configured rejected
            with pytest.raises(QuotaValidationError):
                svc_norm.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="synth-flash-a",
                        logical_operation_id="op-miss-ch",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-miss-ch",
                        channel_id=None,
                        requested_metrics=(
                            MetricUsageRequest(ApiUsageMetric.RPD, 1),
                            MetricUsageRequest(ApiUsageMetric.RPM, 1),
                            MetricUsageRequest(ApiUsageMetric.TPM, 100),
                        ),
                    ),
                )

            # 5. Missing model_id when models are configured (and allow_global_only_requests=False) rejected
            with pytest.raises(QuotaValidationError):
                svc_norm.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="",
                        logical_operation_id="op-miss-model",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-miss-model",
                        channel_id=ch1,
                        requested_metrics=(MetricUsageRequest(ApiUsageMetric.RPD, 1),),
                    ),
                )

            # 6. Optional (required=False) endpoint metric may be omitted
            opt_res = svc_opt.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-opt-ok",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="rk-opt-ok",
                    requested_metrics=(
                        MetricUsageRequest(ApiUsageMetric.RPD, 1),
                        MetricUsageRequest(ApiUsageMetric.RPM, 1),
                    ),
                ),
            )
            assert len(opt_res.rows) == 2

            # 7. Policy tightening between reserve and dispatch releases pending reservation cleanly
            pa_tight = uuid.uuid4()
            svc_opt.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-a",
                    logical_operation_id="op-tight",
                    physical_attempt_id=pa_tight,
                    request_key="rk-tight",
                    requested_metrics=(
                        MetricUsageRequest(ApiUsageMetric.RPD, 1),
                        MetricUsageRequest(ApiUsageMetric.RPM, 1),
                    ),
                ),
            )
            # Updated policy now requires TPM on synth-flash-a!
            tighter_registry = QuotaPolicyRegistry(
                (
                    ProviderQuotaPolicy(
                        provider="gemini",
                        quota_scope="gemini_opt_scope",
                        enabled=True,
                        free_tier_eligible=True,
                        free_tier_only=True,
                        global_limits=(
                            MetricLimitPolicy(
                                metric=ApiUsageMetric.RPD,
                                limit=10,
                                window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                                reset_timezone="America/Los_Angeles",
                            ),
                        ),
                        models=(
                            ModelQuotaPolicy(
                                model_id="synth-flash-a",
                                enabled=True,
                                free_tier_eligible=True,
                                limits=(
                                    MetricLimitPolicy(
                                        metric=ApiUsageMetric.RPM,
                                        limit=5,
                                        window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                                        window_seconds=60,
                                    ),
                                    MetricLimitPolicy(
                                        metric=ApiUsageMetric.TPM,
                                        limit=5_000,
                                        window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                                        window_seconds=60,
                                    ),
                                ),
                            ),
                        ),
                    ),
                )
            )
            svc_tighter = QuotaService(tighter_registry, now_fn=lambda: t0)
            with pytest.raises(QuotaValidationError):
                svc_tighter.mark_dispatching(
                    db,
                    MarkDispatchingCommand(
                        provider="gemini",
                        quota_scope="gemini_opt_scope",
                        physical_attempt_id=pa_tight,
                        request_key="rk-tight",
                    ),
                )
            rows_tight = list(db.scalars(select(ApiUsage).where(ApiUsage.request_key == "rk-tight")))
            assert len(rows_tight) == 2
            assert all(r.state == ApiUsageState.RELEASED.value for r in rows_tight)
    finally:
        engine.dispose()


def test_vf049a_defect02_dispatch_transaction_ownership_and_commit_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect 02: mark_dispatching rejects ambient/nested/external transactions and commit failures."""
    engine, factory = _create_sqlite_quota_factory()
    svc = QuotaService(_v49_registry(), now_fn=lambda: _V49_NOW)

    try:
        cmd = _v49_request("tx-guard", uuid.uuid4())
        with factory() as db:
            svc.reserve_quota(db, cmd)

        # 1. Active ambient outer transaction with unrelated caller write MUST be rejected
        with factory() as db:
            db.execute(
                text(
                    "INSERT INTO users (id, email, password_hash) "
                    "VALUES (:id, 'ambient@test.invalid', 'h')"
                ),
                {"id": uuid.uuid4().hex},
            )
            assert db.in_transaction()
            with pytest.raises(QuotaStateTransitionError):
                svc.mark_dispatching(db, _v49_marker(cmd))
            db.rollback()
            # Unrelated caller write was NOT committed and reservation remains 'reserved'
            user_count = db.execute(text("SELECT COUNT(*) FROM users")).scalar_one()
            assert user_count == 0
            assert set(db.scalars(select(ApiUsage.state))) == {"reserved"}

        # 2. Nested SAVEPOINT transaction MUST be rejected
        with factory() as db:
            with db.begin():
                with db.begin_nested():
                    with pytest.raises(QuotaStateTransitionError):
                        svc.mark_dispatching(db, _v49_marker(cmd))
            assert set(db.scalars(select(ApiUsage.state))) == {"reserved"}

        # 3. Externally managed Connection transaction MUST be rejected
        with engine.connect() as conn:
            ext_tx = conn.begin()
            try:
                with Session(bind=conn, autoflush=False, expire_on_commit=False) as db:
                    with pytest.raises(QuotaStateTransitionError):
                        svc.mark_dispatching(db, _v49_marker(cmd))
            finally:
                ext_tx.rollback()

        # 4. Simulated commit failure raises QuotaStorageUnavailableError (never authorizes send!)
        with factory() as db:
            def _boom() -> None:
                raise OperationalError(
                    "COMMIT",
                    {},
                    Exception("simulated network disconnect during commit"),
                )

            monkeypatch.setattr(db, "commit", _boom)
            with pytest.raises(QuotaStorageUnavailableError):
                svc.mark_dispatching(db, _v49_marker(cmd))

        # 5. Clean owned Session succeeds and rejects duplicate dispatch afterwards
        with Session(engine, expire_on_commit=True) as db:
            res = svc.mark_dispatching(db, _v49_marker(cmd))
            assert not db.in_transaction()
            assert len(res.rows) == 3
            assert all(r.state == ApiUsageState.DISPATCHING.value for r in res.rows)
            with pytest.raises(QuotaStateTransitionError):
                svc.mark_dispatching(db, _v49_marker(cmd))
            assert not db.in_transaction()
    finally:
        engine.dispose()


def test_vf049a_defect04_http_402_provider_wide_isolation_and_fail_closed_corrupt_audit() -> None:
    """Defect 04: HTTP 402 blocks sibling models, ignores single-model clear, and corrupt audit fails closed."""
    engine, factory = _create_sqlite_quota_factory()
    t0 = _V49_NOW
    clock = [t0]
    reg = QuotaPolicyRegistry((_synthetic_gemini_policy(global_rpd_channel_cap=None), _synthetic_youtube_policy()))
    svc = QuotaService(reg, now_fn=lambda: clock[0])

    try:
        with factory() as db:
            # Reserve a pending synth-flash-b attempt BEFORE 402 hits synth-flash-a
            pa_b = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="synth-flash-b",
                    logical_operation_id="op-b-pending",
                    physical_attempt_id=pa_b,
                    request_key="rk-b-pending",
                    requested_metrics=(
                        MetricUsageRequest(ApiUsageMetric.RPD, 1),
                        MetricUsageRequest(ApiUsageMetric.RPM, 1),
                    ),
                ),
            )
            # 402 hits synth-flash-a
            svc.record_provider_cooldown(
                db,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    model_id="synth-flash-a",
                    http_status_code=402,
                ),
            )
            # Pending dispatch for synth-flash-b MUST be blocked & released!
            with pytest.raises(ProviderBillingBlockedError):
                svc.mark_dispatching(
                    db,
                    MarkDispatchingCommand(
                        provider="gemini",
                        quota_scope=_V49_SCOPE,
                        physical_attempt_id=pa_b,
                        request_key="rk-b-pending",
                    ),
                )
            rows_b = list(db.scalars(select(ApiUsage).where(ApiUsage.request_key == "rk-b-pending")))
            assert all(r.state == ApiUsageState.RELEASED.value for r in rows_b)

            # Subsequent ordinary 429 cooldown CANNOT clear 402
            clock[0] = t0 + timedelta(seconds=5)
            svc.record_provider_cooldown(
                db,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    model_id="synth-flash-a",
                    http_status_code=429,
                    retry_after_header="30",
                ),
            )
            assert svc.evaluate_provider_eligibility(
                db, provider="gemini", model_id="synth-flash-b"
            ).billing_required_blocked is True

            # Clearing only model_id='synth-flash-a' CANNOT clear provider-wide 402
            clock[0] = t0 + timedelta(seconds=10)
            svc.clear_provider_block(
                db,
                provider="gemini",
                quota_scope=_V49_SCOPE,
                model_id="synth-flash-a",
                reason="operator_review_cleared",
            )
            assert svc.evaluate_provider_eligibility(
                db, provider="gemini", model_id="synth-flash-b"
            ).billing_required_blocked is True

            # Unrelated provider (youtube) remains unaffected
            assert svc.evaluate_provider_eligibility(db, provider="youtube").eligible is True

            # Provider-wide clear (model_id='') restores eligibility
            clock[0] = t0 + timedelta(seconds=15)
            svc.clear_provider_block(
                db,
                provider="gemini",
                quota_scope=_V49_SCOPE,
                model_id="",
                reason="verified_free_project_config",
            )
            assert svc.evaluate_provider_eligibility(
                db, provider="gemini", model_id="synth-flash-b"
            ).eligible is True

            # Corrupt persisted AuditLog details MUST fail CLOSED (never fail open!)
            from app.quotas.cooldowns import provider_state_entity_id

            clock[0] = t0 + timedelta(seconds=20)
            corrupt_entity_id = provider_state_entity_id(
                provider="gemini",
                model_id="",
                quota_scope=_V49_SCOPE,
            )
            db.execute(
                text(
                    "INSERT INTO audit_logs (id, action, entity_type, entity_id, details, created_at) "
                    "VALUES (:id, 'quota.provider_cooldown_updated', 'quota_provider_state', "
                    ":entity_id, :details, :ts)"
                ),
                {
                    "id": uuid.uuid4().hex,
                    "entity_id": corrupt_entity_id.hex,
                    "details": (
                        '{"provider": "gemini", "quota_scope": "gemini_test_project", '
                        '"model_id": "", "billing_required_blocked": "not-a-bool", '
                        '"cooldown_until": "corrupt-ts"}'
                    ),
                    "ts": clock[0].isoformat(sep=" "),
                },
            )
            db.commit()
            corrupt_elig = svc.evaluate_provider_eligibility(
                db, provider="gemini", model_id="synth-flash-a"
            )
            assert corrupt_elig.eligible is False
            assert corrupt_elig.billing_required_blocked is True
            assert corrupt_elig.disabled_reason == "corrupt_provider_quota_state"
    finally:
        engine.dispose()


def test_vf049a_defect05_retry_after_multi_day_http_date_and_overflow_safety() -> None:
    """Defect 05: Multi-day Retry-After (numeric & HTTP-date) preserved without truncation; overflow-safe."""
    now = datetime(2027, 1, 15, 12, 0, 0, tzinfo=UTC)

    # Numeric 48h preserved verbatim
    p48 = parse_retry_after("172800", now_utc=now)
    assert p48.valid is True and p48.wait_seconds == 172_800 and p48.was_clamped is False

    # HTTP-date 48h in the future preserved verbatim
    p_http48 = parse_retry_after("Sun, 17 Jan 2027 12:00:00 GMT", now_utc=now)
    assert p_http48.valid is True and p_http48.wait_seconds == 172_800 and p_http48.was_clamped is False

    # Absurdly huge value safely clamped without OverflowError
    p_huge = parse_retry_after("999999999999999999999999", now_utc=now)
    assert p_huge.valid is True and p_huge.was_clamped is True and p_huge.retry_at is not None

    # Local backoff without Retry-After stays bounded by max_delay_seconds=900
    local_dec = compute_backoff_delay(
        attempt_number=10,
        base_delay_seconds=15,
        max_delay_seconds=900,
        max_retries=20,
        now_utc=now,
        jitter_fn=lambda _lo, hi: hi,
    )
    assert local_dec.should_retry is True and local_dec.delay_seconds == 900

    # Provider Retry-After=172800 overrides local 900s ceiling and sets should_defer=True
    prov_dec = compute_backoff_delay(
        attempt_number=1,
        base_delay_seconds=15,
        max_delay_seconds=900,
        max_retries=3,
        now_utc=now,
        retry_after_header="172800",
        defer_threshold_seconds=120,
        jitter_fn=lambda lo, _hi: lo,
    )
    assert prov_dec.delay_seconds == 172_800 and prov_dec.should_defer is True

    # Durable restart check: blocked at +25h, unblocked at +48h + 1s
    engine, factory = _create_sqlite_quota_factory()
    try:
        with factory() as db:
            QuotaService(_v49_registry(), now_fn=lambda: now).record_provider_cooldown(
                db,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    http_status_code=429,
                    retry_after_header="Sun, 17 Jan 2027 12:00:00 GMT",
                ),
            )
        with factory() as db:
            elig_25h = QuotaService(
                _v49_registry(), now_fn=lambda: now + timedelta(hours=25)
            ).evaluate_provider_eligibility(db, provider="gemini", model_id=_V49_MODEL)
            assert elig_25h.eligible is False
            elig_48h = QuotaService(
                _v49_registry(), now_fn=lambda: now + timedelta(hours=48, seconds=1)
            ).evaluate_provider_eligibility(db, provider="gemini", model_id=_V49_MODEL)
            assert elig_48h.eligible is True
    finally:
        engine.dispose()


def test_vf049a_defect06_atomic_multi_metric_sweep_and_per_provider_timeouts() -> None:
    """Defect 06: Batch sweep processes complete attempts atomically and honors per-provider timeouts."""
    engine, factory = _create_sqlite_quota_factory()
    t0 = _V49_NOW
    clock = [t0]
    reg = QuotaPolicyRegistry(
        (
            _synthetic_gemini_policy(
                global_rpd_channel_cap=None,
                model_a_rpm=10,
                reservation_ttl_seconds=60,
                stale_dispatch_timeout_seconds=60,
            ),
            ProviderQuotaPolicy(
                provider="youtube",
                quota_scope="youtube_slow_scope",
                enabled=True,
                free_tier_eligible=True,
                free_tier_only=True,
                global_limits=(
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.QUOTA_UNITS,
                        limit=100,
                        window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                        reset_timezone="America/Los_Angeles",
                    ),
                ),
                reservation_ttl_seconds=60,
                stale_dispatch_timeout_seconds=300,
            ),
        )
    )
    svc = QuotaService(reg, now_fn=lambda: clock[0])

    try:
        with factory() as db:
            # Two expired 3-row gemini reserved attempts
            c1 = _v49_request("sweep-1", uuid.uuid4())
            c2 = _v49_request("sweep-2", uuid.uuid4())
            svc.reserve_quota(db, c1)
            svc.reserve_quota(db, c2)

            # One dispatching gemini (60s timeout) + one dispatching youtube (300s timeout)
            c_gem_d = _v49_request("sweep-gem-d", uuid.uuid4())
            svc.reserve_quota(db, c_gem_d)
            svc.mark_dispatching(db, _v49_marker(c_gem_d))

            pa_yt = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="youtube",
                    model_id="",
                    logical_operation_id="yt-op",
                    physical_attempt_id=pa_yt,
                    request_key="sweep-yt-d",
                    requested_metrics=(MetricUsageRequest(ApiUsageMetric.QUOTA_UNITS, 10),),
                ),
            )
            svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="youtube",
                    quota_scope="youtube_slow_scope",
                    physical_attempt_id=pa_yt,
                    request_key="sweep-yt-d",
                ),
            )

            # Advance +120s: gemini stale (>60s), youtube NOT stale (<300s)
            clock[0] = t0 + timedelta(seconds=120)

            # batch_size=1 sweeps exactly 1 complete reserved attempt (3 rows) + 1 complete dispatching attempt (3 rows)
            s1 = svc.reconcile_stale_reservations(db, batch_size=1)
            assert s1.expired_attempts_count == 1 and s1.expired_reserved_count == 3
            assert s1.unknown_attempts_count == 1 and s1.unknown_dispatching_count == 3

            # Verify zero partial splits across c1 / c2 and youtube remained dispatching!
            states_c1 = set(db.scalars(select(ApiUsage.state).where(ApiUsage.request_key == "sweep-1")))
            states_c2 = set(db.scalars(select(ApiUsage.state).where(ApiUsage.request_key == "sweep-2")))
            assert {frozenset(states_c1), frozenset(states_c2)} == {
                frozenset({"expired"}),
                frozenset({"reserved"}),
            }
            yt_state = db.execute(select(ApiUsage.state).where(ApiUsage.request_key == "sweep-yt-d")).scalar_one()
            assert yt_state == ApiUsageState.DISPATCHING.value

            # Second sweep picks up the remaining reserved attempt cleanly
            s2 = svc.reconcile_stale_reservations(db, batch_size=1)
            assert s2.expired_attempts_count == 1 and s2.expired_reserved_count == 3
            assert s2.unknown_attempts_count == 0 and s2.unknown_dispatching_count == 0

            # Third sweep is a no-op
            s3 = svc.reconcile_stale_reservations(db, batch_size=1)
            assert s3.expired_reserved_count == 0 and s3.unknown_dispatching_count == 0
    finally:
        engine.dispose()


def test_vf049a_defect07_bijection_and_set_null_lineage() -> None:
    """Defect 07: 1-to-1 physical_attempt_id <-> request_key bijection holds even after job SET NULL."""
    engine, factory = _create_sqlite_quota_factory()
    svc = QuotaService(_v49_registry(), now_fn=lambda: _V49_NOW)
    try:
        with factory() as db:
            (ch1,) = _seed_channels(db, count=1)
            job_id = uuid.uuid4()
            attempt_id = uuid.uuid4()
            db.execute(
                text("INSERT INTO jobs (id, channel_id, status) VALUES (:j, :c, 'completed')"),
                {"j": job_id.hex, "c": ch1.hex},
            )
            db.execute(
                text("INSERT INTO job_attempts (id, job_id, status) VALUES (:a, :j, 'succeeded')"),
                {"a": attempt_id.hex, "j": job_id.hex},
            )
            db.commit()

            pa = uuid.uuid4()
            base_cmd = ReserveQuotaCommand(
                provider="gemini",
                model_id=_V49_MODEL,
                logical_operation_id="op-bij",
                physical_attempt_id=pa,
                request_key="rk-bij",
                channel_id=ch1,
                job_id=job_id,
                job_attempt_id=attempt_id,
                requested_metrics=(
                    MetricUsageRequest(ApiUsageMetric.RPD, 1),
                    MetricUsageRequest(ApiUsageMetric.RPM, 1),
                    MetricUsageRequest(ApiUsageMetric.TPM, 100),
                ),
            )
            svc.reserve_quota(db, base_cmd)

            # Same request_key + different physical_attempt_id -> rejected
            with pytest.raises(QuotaIdempotencyConflictError):
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id=_V49_MODEL,
                        logical_operation_id="op-bij",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-bij",
                        channel_id=ch1,
                        requested_metrics=base_cmd.requested_metrics,
                    ),
                )

            # Same physical_attempt_id + different request_key -> rejected
            with pytest.raises(QuotaIdempotencyConflictError):
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id=_V49_MODEL,
                        logical_operation_id="op-bij",
                        physical_attempt_id=pa,
                        request_key="rk-bij-other",
                        channel_id=ch1,
                        requested_metrics=base_cmd.requested_metrics,
                    ),
                )

            # Simulate job/attempt retention purge (ON DELETE SET NULL)
            db.execute(text("DELETE FROM job_attempts WHERE id = :a"), {"a": attempt_id.hex})
            db.execute(text("DELETE FROM jobs WHERE id = :j"), {"j": job_id.hex})
            db.commit()

            # Rekeying is STILL rejected after job_id/job_attempt_id became NULL
            with pytest.raises(QuotaIdempotencyConflictError):
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id=_V49_MODEL,
                        logical_operation_id="op-bij",
                        physical_attempt_id=pa,
                        request_key="rk-bij-after-purge",
                        channel_id=ch1,
                        requested_metrics=base_cmd.requested_metrics,
                    ),
                )
            # And idempotent replay with original identity (NULL job refs) still succeeds!
            replay = svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id=_V49_MODEL,
                    logical_operation_id="op-bij",
                    physical_attempt_id=pa,
                    request_key="rk-bij",
                    channel_id=ch1,
                    job_id=None,
                    job_attempt_id=None,
                    requested_metrics=base_cmd.requested_metrics,
                ),
            )
            assert replay.idempotent_replay is True
    finally:
        engine.dispose()


def test_vf049a_defect08_strict_failure_code_and_disabled_reason_sanitization() -> None:
    """Defect 08: Strict allowlist rejects URLs, secrets, free text, and unknown codes."""
    assert "rate_limited" in ALLOWED_QUOTA_FAILURE_CODES
    assert sanitize_failure_code("rate_limited") == "rate_limited"
    assert sanitize_failure_code("provider_http_429") == "provider_http_429"
    assert sanitize_failure_code(None) is None
    assert sanitize_failure_code("") is None

    unsafe_inputs = (
        "https://api.example.invalid/?key=SECRET_123",
        "Bearer sk-secret-token",
        "arbitrary free text with spaces",
        "unrecognized_custom_code",
        "provider_http_999",
        "rate_limited\ninjected",
    )
    for bad in unsafe_inputs:
        with pytest.raises(QuotaValidationError) as exc:
            sanitize_failure_code(bad)
        # Exception message must never echo the unsafe input!
        assert "SECRET_123" not in str(exc.value)
        assert "sk-secret-token" not in str(exc.value)
        assert sanitize_failure_code(bad, strict=False) == "invalid_reason"

    with pytest.raises(QuotaValidationError):
        ReleaseQuotaCommand(
            provider="gemini",
            quota_scope=_V49_SCOPE,
            physical_attempt_id=uuid.uuid4(),
            request_key="rk-1",
            reason="https://evil.invalid/?token=abc",
        )
    with pytest.raises(QuotaValidationError):
        ConfirmQuotaCommand(
            provider="gemini",
            quota_scope=_V49_SCOPE,
            physical_attempt_id=uuid.uuid4(),
            request_key="rk-1",
            failure_code="Raw upstream response body",
        )
    with pytest.raises(QuotaValidationError):
        RecordProviderCooldownCommand(
            provider="gemini",
            quota_scope=_V49_SCOPE,
            http_status_code=429,
            reason="Quota exceeded at https://provider.invalid?key=xyz",
        )
    with pytest.raises(QuotaConfigurationError):
        ProviderQuotaPolicy(
            provider="groq",
            quota_scope="groq_scope",
            enabled=False,
            disabled_reason="Disabled: https://provider.invalid/?api_key=leak",
        )


@pytest.mark.parametrize("expire_on_commit", [True, False])
def test_vf049a_defect09_session_lifecycle_release_across_all_methods(
    expire_on_commit: bool,
) -> None:
    """Defect 09: Every mutating & read method leaves db.in_transaction() == False under default Session."""
    engine, _ = _create_sqlite_quota_factory()
    t0 = _V49_NOW
    clock = [t0]
    svc = QuotaService(_v49_registry(), now_fn=lambda: clock[0])

    try:
        with Session(engine, expire_on_commit=expire_on_commit) as db:
            # 1. reserve_quota + idempotent replay + rejection path
            c1 = _v49_request("lc-1", uuid.uuid4())
            r1 = svc.reserve_quota(db, c1)
            assert not db.in_transaction()
            assert len(r1.rows) == 3 and r1.rows[0].state == "reserved"

            r1_rep = svc.reserve_quota(db, c1)
            assert not db.in_transaction()
            assert r1_rep.idempotent_replay is True

            # 2. mark_dispatching + confirm_quota
            d1 = svc.mark_dispatching(db, _v49_marker(c1))
            assert not db.in_transaction()
            assert d1.dispatched_at == t0 and len(d1.rows) == 3

            cf1 = svc.confirm_quota(
                db,
                ConfirmQuotaCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    physical_attempt_id=c1.physical_attempt_id,
                    request_key=c1.request_key,
                    actual_units_by_metric={ApiUsageMetric.TPM: 42},
                    provider_status_code=200,
                ),
            )
            assert not db.in_transaction()
            assert any(r.units_confirmed == 42 for r in cf1.rows)

            # 3. release_quota_before_dispatch
            c2 = _v49_request("lc-2", uuid.uuid4())
            svc.reserve_quota(db, c2)
            assert not db.in_transaction()
            rel = svc.release_quota_before_dispatch(
                db,
                ReleaseQuotaCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    physical_attempt_id=c2.physical_attempt_id,
                    request_key=c2.request_key,
                    reason="cancelled_pre_send",
                ),
            )
            assert not db.in_transaction()
            assert rel.released_count == 3

            # 4. mark_quota_unknown
            c3 = _v49_request("lc-3", uuid.uuid4())
            svc.reserve_quota(db, c3)
            svc.mark_dispatching(db, _v49_marker(c3))
            unk = svc.mark_quota_unknown(
                db,
                MarkQuotaUnknownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    physical_attempt_id=c3.physical_attempt_id,
                    request_key=c3.request_key,
                    failure_code="provider_timeout",
                ),
            )
            assert not db.in_transaction()
            assert unk.unknown_count == 3

            # 5. Rejection path (RPM=2 reached by c1+c3) ALSO leaves no open transaction
            c_rej = _v49_request("lc-rej", uuid.uuid4())
            with pytest.raises(QuotaExhaustedError):
                svc.reserve_quota(db, c_rej)
            assert not db.in_transaction()

            # 6. reconcile_stale_reservations (advance past rolling window so c4 reserves cleanly)
            clock[0] = t0 + timedelta(seconds=65)
            c4 = _v49_request("lc-4", uuid.uuid4())
            svc.reserve_quota(db, c4)
            assert not db.in_transaction()
            clock[0] = t0 + timedelta(minutes=6)
            sw = svc.reconcile_stale_reservations(db, provider="gemini")
            assert not db.in_transaction()
            assert sw.expired_reserved_count == 3

            # 6. record_provider_cooldown + clear_provider_block
            cd = svc.record_provider_cooldown(
                db,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    http_status_code=429,
                    retry_after_header="60",
                ),
            )
            assert not db.in_transaction()
            assert cd.cooldown_until is not None

            clr = svc.clear_provider_block(
                db,
                provider="gemini",
                quota_scope=_V49_SCOPE,
                reason="operator_review_cleared",
            )
            assert not db.in_transaction()
            assert clr.billing_required_blocked is False

            # 7. Read-only queries close implicit transactions
            _ = svc.evaluate_provider_eligibility(db, provider="gemini", model_id=_V49_MODEL)
            assert not db.in_transaction()
            _ = svc.calculate_available_capacity(
                db, provider="gemini", model_id=_V49_MODEL, metric=ApiUsageMetric.RPD
            )
            assert not db.in_transaction()
            _ = svc.get_quota_snapshot(db, provider="gemini", model_id=_V49_MODEL)
            assert not db.in_transaction()
    finally:
        engine.dispose()


def test_vf049a_section14_global_constrained_capacity_and_exact_rolling_cutoff_boundaries() -> None:
    """Section 14A/14B: Model availability constrained by shared global cap; inclusive >= cutoff across states."""
    engine, factory = _create_sqlite_quota_factory()
    t0 = datetime(2027, 1, 15, 12, 0, 0, tzinfo=UTC)
    clock = [t0]
    reg = QuotaPolicyRegistry(
        (
            _synthetic_gemini_policy(
                global_rpd=2,
                global_rpd_margin=0,
                global_rpd_channel_cap=None,
                model_a_rpd=8,
                model_a_rpm=4,
                model_b_rpm=5,
                reservation_ttl_seconds=300,
            ),
        )
    )
    svc = QuotaService(reg, now_fn=lambda: clock[0])

    try:
        with factory() as db:
            # 14A: Exhaust global RPD=2 using synth-flash-b ONLY
            for i in range(2):
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="synth-flash-b",
                        logical_operation_id=f"op-b-{i}",
                        physical_attempt_id=uuid.uuid4(),
                        request_key=f"rk-b-{i}",
                        requested_metrics=(
                            MetricUsageRequest(ApiUsageMetric.RPD, 1),
                            MetricUsageRequest(ApiUsageMetric.RPM, 1),
                        ),
                    ),
                )
            # synth-flash-a has 0 own RPD used (limit=8), yet shared global RPD is 2/2 exhausted!
            cap_a = svc.calculate_available_capacity(
                db, provider="gemini", model_id="synth-flash-a", metric=ApiUsageMetric.RPD
            )
            assert cap_a.remaining_estimated == 0
            assert cap_a.is_exhausted is True

            snap_a = svc.get_quota_snapshot(db, provider="gemini", model_id="synth-flash-a")
            rpd_a_bucket = next(
                b for b in snap_a.buckets if b.model_id == "synth-flash-a" and b.metric == "rpd"
            )
            assert rpd_a_bucket.remaining_estimated == 0
            assert rpd_a_bucket.is_exhausted is True

        # 14B: Exact inclusive cutoff (cutoff - 1us excluded, == cutoff included, cutoff + 1us included)
        # across all 4 active states: reserved, dispatching, confirmed, unknown
        reg_roll = QuotaPolicyRegistry(
            (
                _synthetic_gemini_policy(
                    global_rpd=20,
                    global_rpd_margin=0,
                    global_rpd_channel_cap=None,
                    model_a_rpd=20,
                    model_a_rpm=4,
                    reservation_ttl_seconds=300,
                ),
            )
        )
        clock[0] = t0
        svc_r = QuotaService(reg_roll, now_fn=lambda: clock[0])
        engine2, factory2 = _create_sqlite_quota_factory()
        try:
            with factory2() as db2:
                # Create 4 rows all timestamped at exact t0 across the 4 active states
                c_res = _v49_request("st-res", uuid.uuid4())
                svc_r.reserve_quota(db2, c_res)

                c_disp = _v49_request("st-disp", uuid.uuid4())
                svc_r.reserve_quota(db2, c_disp)
                svc_r.mark_dispatching(db2, _v49_marker(c_disp))

                c_conf = _v49_request("st-conf", uuid.uuid4())
                svc_r.reserve_quota(db2, c_conf)
                svc_r.mark_dispatching(db2, _v49_marker(c_conf))
                svc_r.confirm_quota(
                    db2,
                    ConfirmQuotaCommand(
                        provider="gemini",
                        quota_scope=_V49_SCOPE,
                        physical_attempt_id=c_conf.physical_attempt_id,
                        request_key=c_conf.request_key,
                        provider_status_code=200,
                    ),
                )

                c_unk = _v49_request("st-unk", uuid.uuid4())
                svc_r.reserve_quota(db2, c_unk)
                svc_r.mark_dispatching(db2, _v49_marker(c_unk))
                svc_r.mark_quota_unknown(
                    db2,
                    MarkQuotaUnknownCommand(
                        provider="gemini",
                        quota_scope=_V49_SCOPE,
                        physical_attempt_id=c_unk.physical_attempt_id,
                        request_key=c_unk.request_key,
                        failure_code="provider_timeout",
                    ),
                )

                # At t0 + 59.999999s (cutoff = t0 - 1us): all 4 included (ts > cutoff)
                clock[0] = t0 + timedelta(seconds=59, microseconds=999_999)
                cap_before = svc_r.calculate_available_capacity(
                    db2, provider="gemini", model_id=_V49_MODEL, metric=ApiUsageMetric.RPM
                )
                assert cap_before.active_total == 4

                # At exact t0 + 60.000000s (cutoff == t0): all 4 STILL included (>= cutoff)
                clock[0] = t0 + timedelta(seconds=60)
                cap_exact = svc_r.calculate_available_capacity(
                    db2, provider="gemini", model_id=_V49_MODEL, metric=ApiUsageMetric.RPM
                )
                assert cap_exact.active_total == 4

                # At t0 + 60.000001s (cutoff = t0 + 1us): all 4 excluded (ts < cutoff)
                clock[0] = t0 + timedelta(seconds=60, microseconds=1)
                cap_after = svc_r.calculate_available_capacity(
                    db2, provider="gemini", model_id=_V49_MODEL, metric=ApiUsageMetric.RPM
                )
                assert cap_after.active_total == 0
        finally:
            engine2.dispose()
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# H. VF-049B Contract Consistency & Provider Retry-After Deadline Regression Tests
# ---------------------------------------------------------------------------


def test_vf049b_all_five_keyword_contracts_and_runtime_binding() -> None:
    """VF-049B (A-G): Verify exact runtime signatures, repository origin, and keyword behavior."""
    # Verify all four symbols originate from this repository's backend/app/quotas directory
    expected_quotas_dir = (BACKEND_DIR / "app" / "quotas").resolve()
    for sym in (
        sanitize_failure_code,
        ReconcileStaleReservationsResult,
        run_stale_reconciliation_batch,
        MetricLimitPolicy,
    ):
        resolved_file = os.path.realpath(inspect.getfile(sym))
        assert os.path.realpath(str(expected_quotas_dir)) in resolved_file

    # 1. sanitize_failure_code supports strict (keyword-only, default True)
    sig_san = inspect.signature(sanitize_failure_code)
    assert "strict" in sig_san.parameters
    assert sig_san.parameters["strict"].default is True
    assert sanitize_failure_code("rate_limited", strict=True) == "rate_limited"
    assert sanitize_failure_code("https://secret.invalid/?token=TOPSECRET", strict=False) == "invalid_reason"
    with pytest.raises(QuotaValidationError) as exc_info:
        sanitize_failure_code("https://secret.invalid/?token=TOPSECRET", strict=True)
    assert "TOPSECRET" not in str(exc_info.value)
    assert "secret.invalid" not in str(exc_info.value)

    # 2 & 3. ReconcileStaleReservationsResult supports expired_attempts_count & unknown_attempts_count
    field_names = {f.name for f in dataclasses.fields(ReconcileStaleReservationsResult)}
    assert {"expired_attempts_count", "unknown_attempts_count"} <= field_names
    res = ReconcileStaleReservationsResult(
        expired_reserved_count=6,
        unknown_dispatching_count=3,
        reconciled_at=_V49_NOW,
        expired_attempts_count=2,
        unknown_attempts_count=1,
    )
    assert res.expired_reserved_count == 6 and res.expired_attempts_count == 2
    assert res.unknown_dispatching_count == 3 and res.unknown_attempts_count == 1

    # 4. run_stale_reconciliation_batch supports per_provider_stale_timeouts
    sig_recon = inspect.signature(run_stale_reconciliation_batch)
    assert "per_provider_stale_timeouts" in sig_recon.parameters
    assert sig_recon.parameters["per_provider_stale_timeouts"].default is None

    # 5. MetricLimitPolicy supports required (default True)
    mlp_default = MetricLimitPolicy(
        metric=ApiUsageMetric.RPD,
        limit=10,
        window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
        reset_timezone="America/Los_Angeles",
    )
    assert mlp_default.required is True
    mlp_optional = MetricLimitPolicy(
        metric=ApiUsageMetric.SEARCH_CALLS_DAY,
        limit=5,
        window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
        reset_timezone="America/Los_Angeles",
        required=False,
    )
    assert mlp_optional.required is False


def test_vf049b_reconciliation_attempt_vs_row_counts_and_per_provider_timeouts() -> None:
    """VF-049B (D, E): Direct run_stale_reconciliation_batch distinguishes attempts from rows & honors map."""
    engine, factory = _create_sqlite_quota_factory()
    t0 = _V49_NOW
    clock = [t0]
    reg = QuotaPolicyRegistry(
        (
            _synthetic_gemini_policy(
                global_rpd_channel_cap=None,
                model_a_rpm=10,
                reservation_ttl_seconds=60,
                stale_dispatch_timeout_seconds=60,
            ),
            ProviderQuotaPolicy(
                provider="youtube",
                quota_scope="youtube_custom_scope",
                enabled=True,
                free_tier_eligible=True,
                free_tier_only=True,
                global_limits=(
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.QUOTA_UNITS,
                        limit=100,
                        window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                        reset_timezone="America/Los_Angeles",
                    ),
                ),
                reservation_ttl_seconds=60,
                stale_dispatch_timeout_seconds=300,
            ),
        )
    )
    svc = QuotaService(reg, now_fn=lambda: clock[0])
    try:
        with factory() as db:
            # 2 expired 3-row reserved gemini attempts (6 rows, 2 attempts)
            svc.reserve_quota(db, _v49_request("vf49b-r1", uuid.uuid4()))
            svc.reserve_quota(db, _v49_request("vf49b-r2", uuid.uuid4()))

            # 1 dispatching 3-row gemini attempt (timeout 60s) + 1 dispatching 1-row youtube attempt (timeout 300s)
            c_gd = _v49_request("vf49b-gd", uuid.uuid4())
            svc.reserve_quota(db, c_gd)
            svc.mark_dispatching(db, _v49_marker(c_gd))

            pa_yt = uuid.uuid4()
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="youtube",
                    model_id="",
                    logical_operation_id="vf49b-yt",
                    physical_attempt_id=pa_yt,
                    request_key="vf49b-yt-d",
                    requested_metrics=(MetricUsageRequest(ApiUsageMetric.QUOTA_UNITS, 5),),
                ),
            )
            svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="youtube",
                    quota_scope="youtube_custom_scope",
                    physical_attempt_id=pa_yt,
                    request_key="vf49b-yt-d",
                ),
            )

            # Call run_stale_reconciliation_batch directly with per_provider_stale_timeouts at +120s
            result = run_stale_reconciliation_batch(
                db,
                db_now=t0 + timedelta(seconds=120),
                stale_dispatch_timeout_seconds=180,
                per_provider_stale_timeouts={
                    ("gemini", _V49_SCOPE): 60,
                    ("youtube", "youtube_custom_scope"): 300,
                },
                batch_size=10,
            )
            db.commit()
            assert result.expired_attempts_count == 2
            assert result.expired_reserved_count == 6
            assert result.unknown_attempts_count == 1
            assert result.unknown_dispatching_count == 3
            yt_state = db.execute(
                select(ApiUsage.state).where(ApiUsage.request_key == "vf49b-yt-d")
            ).scalar_one()
            assert yt_state == ApiUsageState.DISPATCHING.value
    finally:
        engine.dispose()


@pytest.mark.parametrize("status", [429, 503])
def test_vf049b_retry_after_45_days_numeric_persists_across_restart_and_short_cooldown_cannot_reduce(
    status: int,
) -> None:
    """VF-049B (H, J, K): 45-day Retry-After (3888000s) survives restart, ignores local cap, resists shorter cooldown."""
    engine, factory = _create_sqlite_quota_factory()
    t0 = _V49_NOW  # 2027-01-15 18:00:00Z
    forty_five_days_seconds = 3_888_000  # 45 * 86400
    expected_deadline = t0 + timedelta(seconds=forty_five_days_seconds)

    # Explicitly configure a tight local max_cooldown_seconds=86400 (24h) and max_backoff_seconds=900
    # to prove local caps NEVER shorten a valid provider Retry-After deadline!
    tight_local_policy = ProviderQuotaPolicy(
        provider="gemini",
        quota_scope=_V49_SCOPE,
        enabled=True,
        free_tier_eligible=True,
        free_tier_only=True,
        global_limits=(
            MetricLimitPolicy(
                metric=ApiUsageMetric.RPD,
                limit=10,
                window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                reset_timezone="America/Los_Angeles",
            ),
        ),
        models=(
            ModelQuotaPolicy(
                model_id=_V49_MODEL,
                enabled=True,
                free_tier_eligible=True,
                limits=(
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.RPM,
                        limit=5,
                        window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                        window_seconds=60,
                    ),
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.TPM,
                        limit=5_000,
                        window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                        window_seconds=60,
                    ),
                ),
            ),
        ),
        cooldown_policy=CooldownPolicy(
            default_429_cooldown_seconds=60,
            default_503_cooldown_seconds=30,
            max_cooldown_seconds=86_400,  # 24h local fallback cap
            base_backoff_seconds=15,
            max_backoff_seconds=900,
            max_retries=3,
            defer_threshold_seconds=120,
        ),
    )
    reg = QuotaPolicyRegistry((tight_local_policy,))

    try:
        # Pure error decision preserves full 45-day deadline and marks should_defer=True
        err_svc = QuotaService(reg, now_fn=lambda: t0, jitter_fn=lambda lo, _hi: lo)
        err_dec = err_svc.handle_provider_error(
            provider="gemini",
            http_status_code=status,
            retry_after_header=str(forty_five_days_seconds),
            attempt_number=1,
        )
        assert err_dec.cooldown_seconds == forty_five_days_seconds
        assert err_dec.cooldown_until == expected_deadline
        assert err_dec.retry_at == expected_deadline
        assert err_dec.should_defer is True

        # Persist 45-day cooldown in Session 1
        with factory() as db1:
            recorded = err_svc.record_provider_cooldown(
                db1,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    http_status_code=status,
                    retry_after_header=str(forty_five_days_seconds),
                ),
            )
            assert recorded.cooldown_until == expected_deadline

        # Subsequent shorter cooldown (60s) CANNOT reduce the active 45-day deadline
        with factory() as db_short:
            short_svc = QuotaService(reg, now_fn=lambda: t0 + timedelta(hours=1))
            short_state = short_svc.record_provider_cooldown(
                db_short,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    http_status_code=429,
                    retry_after_header="60",
                ),
            )
            assert short_state.cooldown_until == expected_deadline

        # Day 31 after restart: STILL blocked
        with factory() as db_d31:
            svc_d31 = QuotaService(reg, now_fn=lambda: t0 + timedelta(days=31))
            elig_d31 = svc_d31.evaluate_provider_eligibility(
                db_d31, provider="gemini", model_id=_V49_MODEL
            )
            assert elig_d31.eligible is False
            assert elig_d31.status == "cooldown"
            assert elig_d31.cooldown_until == expected_deadline
            with pytest.raises(ProviderCooldownActiveError):
                svc_d31.reserve_quota(db_d31, _v49_request("vf49b-d31", uuid.uuid4()))

        # Day 44 after restart: STILL blocked
        with factory() as db_d44:
            svc_d44 = QuotaService(reg, now_fn=lambda: t0 + timedelta(days=44))
            elig_d44 = svc_d44.evaluate_provider_eligibility(
                db_d44, provider="gemini", model_id=_V49_MODEL
            )
            assert elig_d44.eligible is False
            assert elig_d44.status == "cooldown"
            assert elig_d44.cooldown_until == expected_deadline

        # 1 second before exact deadline: STILL blocked
        with factory() as db_pre:
            svc_pre = QuotaService(reg, now_fn=lambda: expected_deadline - timedelta(seconds=1))
            assert (
                svc_pre.evaluate_provider_eligibility(
                    db_pre, provider="gemini", model_id=_V49_MODEL
                ).eligible
                is False
            )

        # At exact deadline (cooldown_until > db_now is False): ELIGIBLE and reserve succeeds
        with factory() as db_at:
            svc_at = QuotaService(reg, now_fn=lambda: expected_deadline)
            elig_at = svc_at.evaluate_provider_eligibility(
                db_at, provider="gemini", model_id=_V49_MODEL
            )
            assert elig_at.eligible is True
            assert elig_at.status == "available"
            res = svc_at.reserve_quota(db_at, _v49_request("vf49b-d45-ok", uuid.uuid4()))
            assert len(res.rows) == 3
    finally:
        engine.dispose()


def test_vf049b_retry_after_45_days_http_date_and_402_interaction() -> None:
    """VF-049B (I, J): Equivalent 45-day HTTP-date preserved across restart; HTTP 402 still takes precedence."""
    engine, factory = _create_sqlite_quota_factory()
    t0 = _V49_NOW  # Fri, 15 Jan 2027 18:00:00 GMT
    expected_deadline = t0 + timedelta(days=45)  # Mon, 01 Mar 2027 18:00:00 GMT
    http_date_45d = "Mon, 01 Mar 2027 18:00:00 GMT"

    parsed = parse_retry_after(http_date_45d, now_utc=t0)
    assert parsed.valid is True
    assert parsed.source == "http_date"
    assert parsed.wait_seconds == 3_888_000
    assert parsed.retry_at == expected_deadline
    assert parsed.was_clamped is False
    assert parsed.is_unrepresentable is False

    reg = _v49_registry()
    try:
        with factory() as db1:
            QuotaService(reg, now_fn=lambda: t0).record_provider_cooldown(
                db1,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    http_status_code=429,
                    retry_after_header=http_date_45d,
                ),
            )

        # Blocked at Day 31 & Day 44
        for offset_days in (31, 44):
            with factory() as db_chk:
                elig = QuotaService(
                    reg, now_fn=lambda d=offset_days: t0 + timedelta(days=d)
                ).evaluate_provider_eligibility(
                    db_chk, provider="gemini", model_id=_V49_MODEL
                )
                assert elig.eligible is False
                assert elig.cooldown_until == expected_deadline

        # Eligible at exact 45-day deadline
        with factory() as db_ok:
            elig_ok = QuotaService(reg, now_fn=lambda: expected_deadline).evaluate_provider_eligibility(
                db_ok, provider="gemini", model_id=_V49_MODEL
            )
            assert elig_ok.eligible is True

        # Recording HTTP 402 alongside/after cooldown keeps provider blocked even at +45 days!
        with factory() as db_402:
            QuotaService(reg, now_fn=lambda: t0 + timedelta(days=1)).record_provider_cooldown(
                db_402,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    model_id=_V49_MODEL,
                    http_status_code=402,
                ),
            )
        with factory() as db_after:
            elig_after = QuotaService(
                reg, now_fn=lambda: expected_deadline + timedelta(days=10)
            ).evaluate_provider_eligibility(
                db_after, provider="gemini", model_id="synth-flash-b"
            )
            assert elig_after.eligible is False
            assert elig_after.billing_required_blocked is True
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "extreme_header",
    [
        "999999999999999999999999",
        "9" * 200,
        "999999999999999999.5",
        "Wed, 01 Jan 10000 00:00:00 GMT",
    ],
)
def test_vf049b_unrepresentable_retry_after_fails_conservatively_without_overflow_or_early_retry(
    extreme_header: str,
) -> None:
    """VF-049B (L): Unrepresentable Retry-After never overflows, never fails open, and never retries early."""
    t0 = _V49_NOW
    parsed = parse_retry_after(extreme_header, now_utc=t0)
    assert parsed.valid is True
    assert parsed.is_unrepresentable is True
    assert parsed.was_clamped is True
    assert parsed.retry_at == MAX_REPRESENTABLE_COOLDOWN_UTC

    dec = compute_backoff_delay(
        attempt_number=1,
        base_delay_seconds=15,
        max_delay_seconds=900,
        max_retries=3,
        now_utc=t0,
        retry_after_header=extreme_header,
    )
    assert dec.should_retry is False
    assert dec.should_defer is True
    assert dec.retry_at == MAX_REPRESENTABLE_COOLDOWN_UTC
    assert dec.reason == "unrepresentable_retry_after"

    engine, factory = _create_sqlite_quota_factory()
    reg = _v49_registry()
    try:
        svc = QuotaService(reg, now_fn=lambda: t0)
        err_dec = svc.handle_provider_error(
            provider="gemini",
            http_status_code=429,
            retry_after_header=extreme_header,
            attempt_number=1,
        )
        assert err_dec.retryable is False
        assert err_dec.should_defer is True
        assert err_dec.cooldown_until == MAX_REPRESENTABLE_COOLDOWN_UTC
        assert err_dec.failure_code == "unrepresentable_retry_after"

        with factory() as db1:
            state = svc.record_provider_cooldown(
                db1,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    http_status_code=429,
                    retry_after_header=extreme_header,
                ),
            )
            assert state.cooldown_until == MAX_REPRESENTABLE_COOLDOWN_UTC
            assert state.reason == "unrepresentable_retry_after"

        # After restart at +31 days, +45 days, and +100 years: STILL conservatively blocked!
        for future_ts in (
            t0 + timedelta(days=31),
            t0 + timedelta(days=45),
            t0 + timedelta(days=36_500),
        ):
            with factory() as db_f:
                elig = QuotaService(reg, now_fn=lambda ts=future_ts: ts).evaluate_provider_eligibility(
                    db_f, provider="gemini", model_id=_V49_MODEL
                )
                assert elig.eligible is False
                assert elig.status == "cooldown"
                assert elig.cooldown_until == MAX_REPRESENTABLE_COOLDOWN_UTC

        # Explicit operator clear restores eligibility cleanly
        with factory() as db_clr:
            clr_svc = QuotaService(reg, now_fn=lambda: t0 + timedelta(hours=1))
            clr_svc.clear_provider_block(
                db_clr,
                provider="gemini",
                quota_scope=_V49_SCOPE,
                reason="operator_review_cleared",
            )
            assert (
                clr_svc.evaluate_provider_eligibility(
                    db_clr, provider="gemini", model_id=_V49_MODEL
                ).eligible
                is True
            )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# I. VF-049C Post-Push Independent Review Regression Tests
# ---------------------------------------------------------------------------


def test_vf049c_corrupt_cooldown_missing_deadline_and_contradictory_402_fail_closed() -> None:
    """VF-049C Defect 1: Missing cooldown_until, contradictory 402 flags, malformed fields, and unknown actions fail closed."""
    import json

    from app.quotas.cooldowns import provider_state_entity_id

    t0 = _V49_NOW
    reg = _v49_registry()

    # Reproduction A: Record 429 with 45-day Retry-After, then delete 'cooldown_until' key -> MUST fail closed!
    engine_a, factory_a = _create_sqlite_quota_factory()
    try:
        svc_a = QuotaService(reg, now_fn=lambda: t0)
        with factory_a() as db:
            svc_a.record_provider_cooldown(
                db,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    http_status_code=429,
                    retry_after_header="3888000",
                ),
            )
            assert (
                svc_a.evaluate_provider_eligibility(
                    db, provider="gemini", model_id=_V49_MODEL
                ).eligible
                is False
            )
            row = db.execute(
                text("SELECT id, details FROM audit_logs ORDER BY created_at DESC LIMIT 1")
            ).first()
            assert row is not None
            details = json.loads(row[1]) if isinstance(row[1], str) else dict(row[1])
            details.pop("cooldown_until")
            db.execute(
                text("UPDATE audit_logs SET details = :d WHERE id = :id"),
                {"d": json.dumps(details), "id": row[0]},
            )
            db.commit()

        with factory_a() as db_fresh:
            elig_a = QuotaService(reg, now_fn=lambda: t0).evaluate_provider_eligibility(
                db_fresh, provider="gemini", model_id=_V49_MODEL
            )
            assert elig_a.eligible is False
            assert elig_a.billing_required_blocked is True
            assert elig_a.disabled_reason == "corrupt_provider_quota_state"
            with pytest.raises(ProviderBillingBlockedError):
                QuotaService(reg, now_fn=lambda: t0).reserve_quota(
                    db_fresh, _v49_request("vf49c-corrupt-a", uuid.uuid4())
                )
    finally:
        engine_a.dispose()

    # Reproduction B: Record provider-wide HTTP 402, flip billing_required_blocked=False -> MUST fail closed!
    engine_b, factory_b = _create_sqlite_quota_factory()
    try:
        svc_b = QuotaService(reg, now_fn=lambda: t0)
        with factory_b() as db:
            svc_b.record_provider_cooldown(
                db,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    model_id=_V49_MODEL,
                    http_status_code=402,
                ),
            )
            assert (
                svc_b.evaluate_provider_eligibility(
                    db, provider="gemini", model_id="synth-flash-b"
                ).eligible
                is False
            )
            row = db.execute(
                text("SELECT id, details FROM audit_logs ORDER BY created_at DESC LIMIT 1")
            ).first()
            assert row is not None
            details = json.loads(row[1]) if isinstance(row[1], str) else dict(row[1])
            details["billing_required_blocked"] = False
            db.execute(
                text("UPDATE audit_logs SET details = :d WHERE id = :id"),
                {"d": json.dumps(details), "id": row[0]},
            )
            db.commit()

        with factory_b() as db_fresh:
            elig_b = QuotaService(reg, now_fn=lambda: t0).evaluate_provider_eligibility(
                db_fresh, provider="gemini", model_id="synth-flash-b"
            )
            assert elig_b.eligible is False
            assert elig_b.billing_required_blocked is True
            assert elig_b.disabled_reason == "corrupt_provider_quota_state"
    finally:
        engine_b.dispose()

    # Additional malformed/contradictory cases + legitimate event transitions & restart persistence
    engine_c, factory_c = _create_sqlite_quota_factory()
    try:
        entity_id = provider_state_entity_id(
            provider="gemini", model_id="", quota_scope=_V49_SCOPE
        )
        base_valid_cooldown = {
            "provider": "gemini",
            "model_id": "",
            "quota_scope": _V49_SCOPE,
            "billing_required_blocked": False,
            "cooldown_until": (t0 + timedelta(seconds=120)).isoformat(),
            "http_status_code": 429,
            "reason": "rate_limited",
        }
        corrupt_cases: list[tuple[str, dict[str, object]]] = [
            ("quota.provider_cooldown_recorded", {**base_valid_cooldown, "cooldown_until": None}),
            ("quota.unknown_action", base_valid_cooldown),
            ("quota.provider_cooldown_recorded", {k: v for k, v in base_valid_cooldown.items() if k != "reason"}),
            ("quota.provider_cooldown_recorded", {**base_valid_cooldown, "reason": "arbitrary free text"}),
            ("quota.provider_cooldown_recorded", {**base_valid_cooldown, "http_status_code": "429"}),
            ("quota.provider_cooldown_recorded", {**base_valid_cooldown, "http_status_code": 402}),
            ("quota.provider_block_cleared", {**base_valid_cooldown, "http_status_code": None}),
            (
                "quota.provider_block_cleared",
                {
                    **base_valid_cooldown,
                    "billing_required_blocked": True,
                    "cooldown_until": None,
                    "http_status_code": None,
                    "reason": "operator_review_cleared",
                },
            ),
        ]
        clock_sec = 0
        for action, payload in corrupt_cases:
            clock_sec += 5
            with factory_c() as db:
                db.execute(
                    text(
                        "INSERT INTO audit_logs (id, action, entity_type, entity_id, details, created_at) "
                        "VALUES (:id, :action, 'quota_provider_state', :eid, :details, :ts)"
                    ),
                    {
                        "id": uuid.uuid4().hex,
                        "action": action,
                        "eid": entity_id.hex,
                        "details": json.dumps(payload),
                        "ts": (t0 + timedelta(seconds=clock_sec)).isoformat(sep=" "),
                    },
                )
                db.commit()
            with factory_c() as db_chk:
                elig = QuotaService(reg, now_fn=lambda: t0 + timedelta(seconds=clock_sec)).evaluate_provider_eligibility(
                    db_chk, provider="gemini", model_id=_V49_MODEL
                )
                assert elig.eligible is False, f"Failed open on {action}/{payload}"
                assert elig.billing_required_blocked is True
                assert elig.disabled_reason == "corrupt_provider_quota_state"

        # Valid explicit clear restores eligibility
        clock_sec += 10
        with factory_c() as db_clr:
            QuotaService(reg, now_fn=lambda: t0 + timedelta(seconds=clock_sec)).clear_provider_block(
                db_clr,
                provider="gemini",
                quota_scope=_V49_SCOPE,
                reason="operator_review_cleared",
            )
        with factory_c() as db_ok:
            assert (
                QuotaService(reg, now_fn=lambda: t0 + timedelta(seconds=clock_sec)).evaluate_provider_eligibility(
                    db_ok, provider="gemini", model_id=_V49_MODEL
                ).eligible
                is True
            )

        # Legitimate combination: HTTP 402 retained through subsequent HTTP 429 cooldown
        clock_sec += 10
        with factory_c() as db_402:
            s = QuotaService(reg, now_fn=lambda: t0 + timedelta(seconds=clock_sec))
            s.record_provider_cooldown(
                db_402,
                RecordProviderCooldownCommand(
                    provider="gemini", quota_scope=_V49_SCOPE, http_status_code=402
                ),
            )
        clock_sec += 10
        with factory_c() as db_429_after_402:
            s = QuotaService(reg, now_fn=lambda: t0 + timedelta(seconds=clock_sec))
            s.record_provider_cooldown(
                db_429_after_402,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    http_status_code=429,
                    retry_after_header="120",
                ),
            )
        with factory_c() as db_chk2:
            elig2 = QuotaService(reg, now_fn=lambda: t0 + timedelta(seconds=clock_sec)).evaluate_provider_eligibility(
                db_chk2, provider="gemini", model_id="synth-flash-b"
            )
            assert elig2.eligible is False
            assert elig2.billing_required_blocked is True
            assert elig2.disabled_reason != "corrupt_provider_quota_state"

        # Valid clear -> valid short cooldown -> expires cleanly across restart
        clock_sec += 10
        with factory_c() as db_exp:
            s = QuotaService(reg, now_fn=lambda: t0 + timedelta(seconds=clock_sec))
            s.clear_provider_block(db_exp, provider="gemini", quota_scope=_V49_SCOPE)
        clock_sec += 5
        with factory_c() as db_cd:
            s = QuotaService(reg, now_fn=lambda: t0 + timedelta(seconds=clock_sec))
            s.record_provider_cooldown(
                db_cd,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    http_status_code=429,
                    retry_after_header="60",
                ),
            )
        with factory_c() as db_after_exp:
            elig_exp = QuotaService(
                reg, now_fn=lambda: t0 + timedelta(seconds=clock_sec + 60)
            ).evaluate_provider_eligibility(db_after_exp, provider="gemini", model_id=_V49_MODEL)
            assert elig_exp.eligible is True
    finally:
        engine_c.dispose()


def test_vf049c_mixed_provider_reconciliation_no_starvation_across_scopes() -> None:
    """VF-049C Defect 2: Older non-stale slow-timeout attempts never starve fast-timeout providers or scopes."""
    engine, factory = _create_sqlite_quota_factory()
    t0 = _V49_NOW
    clock = [t0]

    # Exact reproduction + larger multi-scope population:
    # - gemini / gemini_slow: timeout=3600s (12 older non-stale attempts at T0)
    # - gemini / gemini_fast: timeout=30s (2 stale attempts at T0 + 60s)
    # - youtube / yt_fast: timeout=30s (2 stale attempts at T0 + 60s)
    reg = QuotaPolicyRegistry(
        (
            ProviderQuotaPolicy(
                provider="gemini",
                quota_scope="gemini_slow",
                enabled=True,
                free_tier_eligible=True,
                free_tier_only=True,
                global_limits=(
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.RPD,
                        limit=50,
                        window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                        reset_timezone="America/Los_Angeles",
                    ),
                ),
                models=(
                    ModelQuotaPolicy(
                        model_id=_V49_MODEL,
                        enabled=True,
                        free_tier_eligible=True,
                        limits=(
                            MetricLimitPolicy(
                                metric=ApiUsageMetric.RPM,
                                limit=50,
                                window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                                window_seconds=60,
                            ),
                        ),
                    ),
                ),
                stale_dispatch_timeout_seconds=3600,
            ),
            ProviderQuotaPolicy(
                provider="gemini",
                quota_scope="gemini_fast",
                enabled=True,
                free_tier_eligible=True,
                free_tier_only=True,
                global_limits=(
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.RPD,
                        limit=50,
                        window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                        reset_timezone="America/Los_Angeles",
                    ),
                ),
                models=(
                    ModelQuotaPolicy(
                        model_id=_V49_MODEL,
                        enabled=True,
                        free_tier_eligible=True,
                        limits=(
                            MetricLimitPolicy(
                                metric=ApiUsageMetric.RPM,
                                limit=50,
                                window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                                window_seconds=60,
                            ),
                        ),
                    ),
                ),
                stale_dispatch_timeout_seconds=30,
            ),
            ProviderQuotaPolicy(
                provider="youtube",
                quota_scope="yt_fast",
                enabled=True,
                free_tier_eligible=True,
                free_tier_only=True,
                global_limits=(
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.QUOTA_UNITS,
                        limit=100,
                        window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                        reset_timezone="America/Los_Angeles",
                    ),
                ),
                stale_dispatch_timeout_seconds=30,
            ),
        )
    )
    svc = QuotaService(reg, now_fn=lambda: clock[0])

    try:
        with factory() as db:
            # 12 older non-stale Gemini slow-scope attempts at T0 (>> batch_size * 4 = 4)
            for idx in range(12):
                pa = uuid.uuid4()
                rk = f"gem-slow-{idx}"
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        quota_scope="gemini_slow",
                        model_id=_V49_MODEL,
                        logical_operation_id=f"op-gs-{idx}",
                        physical_attempt_id=pa,
                        request_key=rk,
                        requested_metrics=(
                            MetricUsageRequest(ApiUsageMetric.RPD, 1),
                            MetricUsageRequest(ApiUsageMetric.RPM, 1),
                        ),
                    ),
                )
                svc.mark_dispatching(
                    db,
                    MarkDispatchingCommand(
                        provider="gemini",
                        quota_scope="gemini_slow",
                        physical_attempt_id=pa,
                        request_key=rk,
                    ),
                )

            # At T0 + 60s, dispatch 2 fast-scope Gemini attempts and 2 fast-scope YouTube attempts
            clock[0] = t0 + timedelta(seconds=60)
            for idx in range(2):
                pa_gf = uuid.uuid4()
                rk_gf = f"gem-fast-{idx}"
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        quota_scope="gemini_fast",
                        model_id=_V49_MODEL,
                        logical_operation_id=f"op-gf-{idx}",
                        physical_attempt_id=pa_gf,
                        request_key=rk_gf,
                        requested_metrics=(
                            MetricUsageRequest(ApiUsageMetric.RPD, 1),
                            MetricUsageRequest(ApiUsageMetric.RPM, 1),
                        ),
                    ),
                )
                svc.mark_dispatching(
                    db,
                    MarkDispatchingCommand(
                        provider="gemini",
                        quota_scope="gemini_fast",
                        physical_attempt_id=pa_gf,
                        request_key=rk_gf,
                    ),
                )
                pa_yt = uuid.uuid4()
                rk_yt = f"yt-fast-{idx}"
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="youtube",
                        quota_scope="yt_fast",
                        model_id="",
                        logical_operation_id=f"op-yt-{idx}",
                        physical_attempt_id=pa_yt,
                        request_key=rk_yt,
                        requested_metrics=(MetricUsageRequest(ApiUsageMetric.QUOTA_UNITS, 1),),
                    ),
                )
                svc.mark_dispatching(
                    db,
                    MarkDispatchingCommand(
                        provider="youtube",
                        quota_scope="yt_fast",
                        physical_attempt_id=pa_yt,
                        request_key=rk_yt,
                    ),
                )

            # At T0 + 120s, 4 sweeps with batch_size=1 MUST process all 4 fast attempts on the first 4 sweeps!
            clock[0] = t0 + timedelta(seconds=120)
            for sweep_idx in range(4):
                sw = svc.reconcile_stale_reservations(db, batch_size=1)
                assert sw.unknown_attempts_count == 1, f"Sweep {sweep_idx + 1} starved: {sw}"

            # 5th sweep finds 0 remaining stale attempts while all 12 gemini_slow attempts stay 'dispatching'
            sw5 = svc.reconcile_stale_reservations(db, batch_size=1)
            assert sw5.unknown_attempts_count == 0
            slow_states = set(
                db.scalars(
                    select(ApiUsage.state).where(ApiUsage.quota_scope == "gemini_slow")
                )
            )
            fast_states = set(
                db.scalars(
                    select(ApiUsage.state).where(
                        ApiUsage.quota_scope.in_(("gemini_fast", "yt_fast"))
                    )
                )
            )
            assert slow_states == {ApiUsageState.DISPATCHING.value}
            assert fast_states == {ApiUsageState.UNKNOWN.value}
    finally:
        engine.dispose()


def test_vf049c_retry_after_parser_robustness_and_policy_persistence() -> None:
    """VF-049C Defect 3: Leading zeros (5000+), non-ASCII digits ('²'), and year-9999 tz overflow never crash."""
    t0 = _V49_NOW
    engine, factory = _create_sqlite_quota_factory()
    reg = _v49_registry()

    try:
        svc = QuotaService(reg, now_fn=lambda: t0, jitter_fn=lambda lo, _hi: lo)

        # Case A: "0" * 5000 + "60" -> valid 60s (no ValueError from Python int digit limit)
        hdr_a = "0" * 5000 + "60"
        pa = parse_retry_after(hdr_a, now_utc=t0)
        assert pa.valid is True and pa.wait_seconds == 60 and pa.retry_at == t0 + timedelta(seconds=60)
        assert pa.is_unrepresentable is False
        dec_a = svc.handle_provider_error(provider="gemini", http_status_code=429, retry_after_header=hdr_a)
        assert dec_a.retryable is True and dec_a.cooldown_seconds == 60
        with factory() as db:
            st_a = svc.record_provider_cooldown(
                db,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    http_status_code=429,
                    retry_after_header=hdr_a,
                ),
            )
            assert st_a.cooldown_until == t0 + timedelta(seconds=60)

        # Exact integer ceiling on huge fractional tail without float precision/overflow issues
        hdr_frac = "0" * 5000 + "60." + "0" * 5000 + "1"
        pf = parse_retry_after(hdr_frac, now_utc=t0)
        assert pf.valid is True and pf.wait_seconds == 61 and pf.is_unrepresentable is False

        # Case B: Non-ASCII digits ("²", Arabic-Indic "٦٠") -> invalid header, falls back to bounded local cooldown
        for non_ascii in ("\u00b2", "\u0666\u0660"):
            pb = parse_retry_after(non_ascii, now_utc=t0)
            assert pb.valid is False and pb.source == "invalid" and pb.wait_seconds is None
            dec_b = svc.handle_provider_error(
                provider="gemini", http_status_code=429, retry_after_header=non_ascii
            )
            assert dec_b.retryable is True and dec_b.cooldown_seconds == 60

        # Case C: "Fri, 31 Dec 9999 23:59:59 -0100" -> OverflowError caught, fails conservatively to MAX_REPRESENTABLE_COOLDOWN_UTC
        hdr_c = "Fri, 31 Dec 9999 23:59:59 -0100"
        pc = parse_retry_after(hdr_c, now_utc=t0)
        assert pc.valid is True and pc.is_unrepresentable is True
        assert pc.retry_at == MAX_REPRESENTABLE_COOLDOWN_UTC
        dec_c = svc.handle_provider_error(
            provider="gemini", http_status_code=429, retry_after_header=hdr_c
        )
        assert dec_c.retryable is False and dec_c.should_defer is True
        assert dec_c.cooldown_until == MAX_REPRESENTABLE_COOLDOWN_UTC
        assert dec_c.failure_code == "unrepresentable_retry_after"
        with factory() as db:
            st_c = svc.record_provider_cooldown(
                db,
                RecordProviderCooldownCommand(
                    provider="gemini",
                    quota_scope=_V49_SCOPE,
                    http_status_code=429,
                    retry_after_header=hdr_c,
                ),
            )
            assert st_c.cooldown_until == MAX_REPRESENTABLE_COOLDOWN_UTC
            assert st_c.reason == "unrepresentable_retry_after"

        # Underflow near year 0001 -> past date without OverflowError
        hdr_past = "Mon, 01 Jan 0001 00:00:00 +0100"
        pp = parse_retry_after(hdr_past, now_utc=t0)
        assert pp.valid is True and pp.was_past_date is True and pp.wait_seconds == 0
    finally:
        engine.dispose()


def test_vf049c_exception_messages_never_leak_raw_request_keys_or_untrusted_inputs() -> None:
    """VF-049C Defect 4: Raw request_key and arbitrary untrusted inputs are never echoed in quota diagnostics."""
    from app.quotas.windows import validate_timezone_name

    marker = "example.invalid/?key=DUMMY_MARKER"
    engine, factory = _create_sqlite_quota_factory()
    reg = _v49_registry()
    svc = QuotaService(reg, now_fn=lambda: _V49_NOW)

    try:
        with factory() as db:
            # 1. Missing reservation across confirm, mark_dispatching, release, mark_unknown
            with pytest.raises(QuotaReservationNotFoundError) as exc_conf:
                svc.confirm_quota(
                    db,
                    ConfirmQuotaCommand(
                        provider="gemini",
                        quota_scope=_V49_SCOPE,
                        physical_attempt_id=uuid.uuid4(),
                        request_key=marker,
                    ),
                )
            assert "example.invalid" not in str(exc_conf.value)
            assert "DUMMY_MARKER" not in str(exc_conf.value)

            with pytest.raises(QuotaReservationNotFoundError) as exc_disp:
                svc.mark_dispatching(
                    db,
                    MarkDispatchingCommand(
                        provider="gemini",
                        quota_scope=_V49_SCOPE,
                        physical_attempt_id=uuid.uuid4(),
                        request_key=marker,
                    ),
                )
            assert "DUMMY_MARKER" not in str(exc_disp.value)

            # 2. Unallowlisted model_id never echoed in exception or eligibility disabled_reason
            with pytest.raises(ProviderDisabledError) as exc_model:
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id=marker,
                        logical_operation_id="op-bad-model",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="rk-safe",
                        requested_metrics=(MetricUsageRequest(ApiUsageMetric.RPD, 1),),
                    ),
                )
            assert "DUMMY_MARKER" not in str(exc_model.value)
            assert "DUMMY_MARKER" not in (exc_model.value.disabled_reason or "")
            assert exc_model.value.model_id == ""

            elig = svc.evaluate_provider_eligibility(db, provider="gemini", model_id=marker)
            assert elig.eligible is False
            assert "DUMMY_MARKER" not in (elig.disabled_reason or "")
            assert elig.model_id == ""

        # 3. Unknown snake_case failure_code, invalid timezone, and invalid metric never echo caller value
        with pytest.raises(QuotaValidationError) as exc_code:
            sanitize_failure_code("synthetic_secret_slug_99", strict=True)
        assert "synthetic_secret_slug_99" not in str(exc_code.value)

        with pytest.raises(QuotaConfigurationError) as exc_tz:
            validate_timezone_name("https://tz.invalid/?token=DUMMY_TZ")
        assert "DUMMY_TZ" not in str(exc_tz.value)
        assert "tz.invalid" not in str(exc_tz.value)

        from collections.abc import Callable

        def _invoke(ctor: Callable[..., object], *args: object) -> object:
            return ctor(*args)

        with pytest.raises(QuotaValidationError) as exc_metric:
            _invoke(MetricUsageRequest, "synthetic_metric_secret", 1)
        assert "synthetic_metric_secret" not in str(exc_metric.value)
    finally:
        engine.dispose()


def test_vf049c_persisted_cooldown_iso_utc_overflow_and_underflow_fail_closed() -> None:
    """VF-049C: Unrepresentable persisted ISO timestamps (UTC overflow/underflow) fail closed cleanly."""
    import json

    from app.quotas.cooldowns import _parse_iso_utc_strict, provider_state_entity_id

    # Direct parser verification: both exact inputs fail closed without raising OverflowError
    assert _parse_iso_utc_strict("9999-12-31T23:59:59-01:00") == (False, None)
    assert _parse_iso_utc_strict("0001-01-01T00:00:00+01:00") == (False, None)

    # Valid non-UTC offset conversion remains preserved
    valid_ok, valid_utc = _parse_iso_utc_strict("2027-01-15T20:00:00+02:00")
    assert valid_ok is True
    assert valid_utc == datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)

    t0 = _V49_NOW
    reg = _v49_registry()
    entity_id = provider_state_entity_id(
        provider="gemini", model_id="", quota_scope=_V49_SCOPE
    )

    engine, factory = _create_sqlite_quota_factory()
    try:
        clock_sec = 0
        for bad_iso in ("9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00"):
            clock_sec += 10
            with factory() as db_insert:
                db_insert.execute(
                    text(
                        "INSERT INTO audit_logs (id, action, entity_type, entity_id, details, created_at) "
                        "VALUES (:id, 'quota.provider_cooldown_recorded', 'quota_provider_state', "
                        ":eid, :details, :ts)"
                    ),
                    {
                        "id": uuid.uuid4().hex,
                        "eid": entity_id.hex,
                        "details": json.dumps(
                            {
                                "provider": "gemini",
                                "model_id": "",
                                "quota_scope": _V49_SCOPE,
                                "billing_required_blocked": False,
                                "cooldown_until": bad_iso,
                                "http_status_code": 429,
                                "reason": "rate_limited",
                            }
                        ),
                        "ts": (t0 + timedelta(seconds=clock_sec)).isoformat(sep=" "),
                    },
                )
                db_insert.commit()

            # Fresh session must fail closed (never crash with OverflowError or allow early requests)
            with factory() as db_fresh:
                svc_fresh = QuotaService(reg, now_fn=lambda: t0 + timedelta(seconds=clock_sec))
                elig = svc_fresh.evaluate_provider_eligibility(
                    db_fresh, provider="gemini", model_id=_V49_MODEL
                )
                assert elig.eligible is False
                assert elig.billing_required_blocked is True
                assert elig.disabled_reason == "corrupt_provider_quota_state"
                with pytest.raises(ProviderBillingBlockedError):
                    svc_fresh.reserve_quota(
                        db_fresh, _v49_request(f"vf49c-iso-{clock_sec}", uuid.uuid4())
                    )

        # Explicit operator clear recovers cleanly
        clock_sec += 10
        with factory() as db_clr:
            QuotaService(reg, now_fn=lambda: t0 + timedelta(seconds=clock_sec)).clear_provider_block(
                db_clr,
                provider="gemini",
                quota_scope=_V49_SCOPE,
                reason="operator_review_cleared",
            )
        with factory() as db_ok:
            assert (
                QuotaService(reg, now_fn=lambda: t0 + timedelta(seconds=clock_sec)).evaluate_provider_eligibility(
                    db_ok, provider="gemini", model_id=_V49_MODEL
                ).eligible
                is True
            )

        # Valid non-UTC persisted cooldown timestamp converts cleanly and expires on schedule
        clock_sec += 10
        valid_deadline_offset = "2027-01-15T20:05:00+02:00"  # == 2027-01-15T18:05:00Z (t0 + 5m)
        with factory() as db_valid:
            db_valid.execute(
                text(
                    "INSERT INTO audit_logs (id, action, entity_type, entity_id, details, created_at) "
                    "VALUES (:id, 'quota.provider_cooldown_recorded', 'quota_provider_state', "
                    ":eid, :details, :ts)"
                ),
                {
                    "id": uuid.uuid4().hex,
                    "eid": entity_id.hex,
                    "details": json.dumps(
                        {
                            "provider": "gemini",
                            "model_id": "",
                            "quota_scope": _V49_SCOPE,
                            "billing_required_blocked": False,
                            "cooldown_until": valid_deadline_offset,
                            "http_status_code": 429,
                            "reason": "rate_limited",
                        }
                    ),
                    "ts": (t0 + timedelta(seconds=clock_sec)).isoformat(sep=" "),
                },
            )
            db_valid.commit()

        with factory() as db_before_exp:
            elig_before = QuotaService(
                reg, now_fn=lambda: t0 + timedelta(minutes=4)
            ).evaluate_provider_eligibility(db_before_exp, provider="gemini", model_id=_V49_MODEL)
            assert elig_before.eligible is False
            assert elig_before.status == "cooldown"
            assert elig_before.cooldown_until == t0 + timedelta(minutes=5)

        with factory() as db_after_exp:
            elig_after = QuotaService(
                reg, now_fn=lambda: t0 + timedelta(minutes=5)
            ).evaluate_provider_eligibility(db_after_exp, provider="gemini", model_id=_V49_MODEL)
            assert elig_after.eligible is True
    finally:
        engine.dispose()
