"""Isolated GitHub Actions PostgreSQL 17 shared quota concurrency verifier (VF-049/VF-049A).

This module lives outside default pytest discovery and runs exclusively inside
GitHub Actions against the fresh, disposable PostgreSQL 17 service container
already upgraded to Alembic head by ``verify_ci_migrations.py``.

Safety guarantees:
- Reuses ``build_ci_database_url`` and ``verify_target_identity`` so it refuses
  to run locally, rejects any inherited ``DATABASE_URL``, never reads
  ``backend/.env``, and never targets Neon or production.
- Verifies all 32 real multi-connection PostgreSQL 17 quota concurrency,
  mandatory-dimension, transaction-ownership, midnight-rollover lock-order,
  atomic multi-metric stale cleanup, locked-sibling skip, mixed-provider
  timeout starvation prevention, corrupt persisted cooldown fail-closed,
  cross-model HTTP 402, long Retry-After, physical-attempt bijection, default
  Session release, confirmation-vs-reservation serialization, and cross-worker
  cooldown scenarios using deterministic ``threading.Barrier`` synchronization.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import sys
import threading
import uuid

from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.jobs.service import JobLifecycleService  # noqa: E402
from app.models.api_usage import (  # noqa: E402
    ApiUsage,
    ApiUsageMetric,
    ApiUsageState,
    ApiUsageWindowKind,
)
from app.quotas import (  # noqa: E402
    ConfirmQuotaCommand,
    MarkDispatchingCommand,
    MetricLimitPolicy,
    MetricUsageRequest,
    ModelQuotaPolicy,
    ProviderBillingBlockedError,
    ProviderCooldownActiveError,
    ProviderDisabledError,
    ProviderQuotaPolicy,
    QuotaConfigurationError,
    QuotaExhaustedError,
    QuotaIdempotencyConflictError,
    QuotaPolicyRegistry,
    QuotaService,
    QuotaStateTransitionError,
    QuotaValidationError,
    RecordProviderCooldownCommand,
    ReleaseQuotaCommand,
    ReserveQuotaCommand,
)
from scripts.verify_ci_migrations import (  # noqa: E402
    EXPECTED_HEAD_APP_TABLES,
    EXPECTED_HEAD_REVISION,
    EXPECTED_HEAD_UPGRADED_TABLES,
    SafetyGuardError,
    VerificationError,
    build_ci_database_url,
    verify_target_identity,
)

_BARRIER_TIMEOUT_SECONDS = 15.0
_THREAD_TIMEOUT_SECONDS = 25.0
_TRUNCATE_TABLES_SQL = "TRUNCATE TABLE " + ", ".join(reversed(EXPECTED_HEAD_APP_TABLES))


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise VerificationError(message)


def _truncate_app_tables(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text(_TRUNCATE_TABLES_SQL))


def _verify_all_app_tables_empty(engine: Engine) -> None:
    with engine.connect() as conn:
        for table_name in EXPECTED_HEAD_APP_TABLES:
            count = conn.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar_one()
            _assert(
                int(count) == 0,
                f"Expected 0 rows in '{table_name}' after quota concurrency suite, found {count}.",
            )


def _make_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _metrics_a(tpm: int = 100) -> tuple[MetricUsageRequest, ...]:
    return (
        MetricUsageRequest(ApiUsageMetric.RPD, 1),
        MetricUsageRequest(ApiUsageMetric.RPM, 1),
        MetricUsageRequest(ApiUsageMetric.TPM, tpm),
    )


def _metrics_b() -> tuple[MetricUsageRequest, ...]:
    return (
        MetricUsageRequest(ApiUsageMetric.RPD, 1),
        MetricUsageRequest(ApiUsageMetric.RPM, 1),
    )


def _seed_owner_and_channels(engine: Engine, count: int = 2) -> tuple[uuid.UUID, list[uuid.UUID]]:
    with engine.begin() as conn:
        uid = conn.execute(
            text(
                "INSERT INTO users (email, password_hash) "
                "VALUES ('ci-quota-admin@example.invalid', 'h-quota') RETURNING id"
            )
        ).scalar_one()
        cids: list[uuid.UUID] = []
        for idx in range(count):
            cid = conn.execute(
                text(
                    "INSERT INTO channels (owner_id, slug, display_name, status, activated_at) "
                    "VALUES (:u, :slug, :name, 'active', now()) RETURNING id"
                ),
                {"u": uid, "slug": f"ci-q-ch{idx+1}", "name": f"CI Quota Ch {idx+1}"},
            ).scalar_one()
            cids.append(cid)
    return uid, cids


def _base_registry(
    *,
    enabled: bool = True,
    disabled_reason: str | None = None,
    global_rpd: int = 20,
    global_margin: int = 0,
    global_ch_cap: int | None = None,
    model_a_rpm: int = 10,
    model_a_tpm: int = 10_000,
    model_a_rpd: int | None = None,
    model_b_rpm: int = 10,
    ttl_seconds: int = 120,
    stale_dispatch_seconds: int = 180,
) -> QuotaPolicyRegistry:
    model_a_limits: list[MetricLimitPolicy] = [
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
    ]
    if model_a_rpd is not None:
        model_a_limits.append(
            MetricLimitPolicy(
                metric=ApiUsageMetric.RPD,
                limit=model_a_rpd,
                window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                reset_timezone="America/Los_Angeles",
            )
        )
    return QuotaPolicyRegistry(
        (
            ProviderQuotaPolicy(
                provider="gemini",
                quota_scope="ci_gemini_project",
                enabled=enabled,
                disabled_reason=disabled_reason,
                free_tier_eligible=True,
                free_tier_only=True,
                global_limits=(
                    MetricLimitPolicy(
                        metric=ApiUsageMetric.RPD,
                        limit=global_rpd,
                        window_kind=ApiUsageWindowKind.CALENDAR_DAY_TZ,
                        reset_timezone="America/Los_Angeles",
                        safety_margin=global_margin,
                        channel_fairness_cap=global_ch_cap,
                    ),
                ),
                models=(
                    ModelQuotaPolicy(
                        model_id="ci-flash-a",
                        enabled=True,
                        free_tier_eligible=True,
                        limits=tuple(model_a_limits),
                    ),
                    ModelQuotaPolicy(
                        model_id="ci-flash-b",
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
                reservation_ttl_seconds=ttl_seconds,
                stale_dispatch_timeout_seconds=stale_dispatch_seconds,
            ),
        )
    )


# ---------------------------------------------------------------------------
# Original 16 Real PostgreSQL 17 Concurrency & Lifecycle Scenarios (Preserved)
# ---------------------------------------------------------------------------


def scenario_01_two_workers_race_for_last_slot(engine: Engine) -> None:
    """1. Two workers race for 1 remaining request -> strictly 1 succeeds."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(global_rpd=1))
    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _worker(idx: int) -> str:
        with factory() as db:
            barrier.wait()
            try:
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="ci-flash-a",
                        logical_operation_id=f"s1-op-{idx}",
                        physical_attempt_id=uuid.uuid4(),
                        request_key=f"s1-rk-{idx}",
                        requested_metrics=_metrics_a(),
                    ),
                )
                return "ok"
            except QuotaExhaustedError:
                return "exhausted"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [f.result(timeout=_THREAD_TIMEOUT_SECONDS) for f in [pool.submit(_worker, i) for i in range(2)]]
    _assert(outcomes.count("ok") == 1 and outcomes.count("exhausted") == 1, f"Scenario 1 mismatch: {outcomes}")


def scenario_02_multiple_workers_compete_for_shared_cap(engine: Engine) -> None:
    """2. Six workers compete for shared cap=3 -> strictly 3 succeed, zero oversubscription."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(global_rpd=3))
    barrier = threading.Barrier(6, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _worker(idx: int) -> str:
        with factory() as db:
            barrier.wait()
            try:
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="ci-flash-a",
                        logical_operation_id=f"s2-op-{idx}",
                        physical_attempt_id=uuid.uuid4(),
                        request_key=f"s2-rk-{idx}",
                        requested_metrics=_metrics_a(),
                    ),
                )
                return "ok"
            except QuotaExhaustedError:
                return "exhausted"

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = [f.result(timeout=_THREAD_TIMEOUT_SECONDS) for f in [pool.submit(_worker, i) for i in range(6)]]
    _assert(outcomes.count("ok") == 3 and outcomes.count("exhausted") == 3, f"Scenario 2 mismatch: {outcomes}")


def scenario_03_different_models_share_provider_global_limit(engine: Engine) -> None:
    """3. Competing models ci-flash-a and ci-flash-b share global RPD=2."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(global_rpd=2))
    barrier = threading.Barrier(4, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _worker(idx: int) -> str:
        model = "ci-flash-a" if idx % 2 == 0 else "ci-flash-b"
        metrics = _metrics_a() if idx % 2 == 0 else _metrics_b()
        with factory() as db:
            barrier.wait()
            try:
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id=model,
                        logical_operation_id=f"s3-op-{idx}",
                        physical_attempt_id=uuid.uuid4(),
                        request_key=f"s3-rk-{idx}",
                        requested_metrics=metrics,
                    ),
                )
                return "ok"
            except QuotaExhaustedError:
                return "exhausted"

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = [f.result(timeout=_THREAD_TIMEOUT_SECONDS) for f in [pool.submit(_worker, i) for i in range(4)]]
    _assert(outcomes.count("ok") == 2 and outcomes.count("exhausted") == 2, f"Scenario 3 mismatch: {outcomes}")


def scenario_04_channels_share_global_limit_and_respect_channel_fairness(engine: Engine) -> None:
    """4. Channels share global RPD=3 while channel fairness cap=2 prevents ch1 starvation."""
    _, (ch1, ch2) = _seed_owner_and_channels(engine, count=2)
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(global_rpd=3, global_ch_cap=2))
    barrier = threading.Barrier(5, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _worker(idx: int) -> tuple[str, str]:
        ch = ch1 if idx < 4 else ch2
        label = "ch1" if idx < 4 else "ch2"
        with factory() as db:
            barrier.wait()
            try:
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="ci-flash-a",
                        logical_operation_id=f"s4-op-{idx}",
                        physical_attempt_id=uuid.uuid4(),
                        request_key=f"s4-rk-{idx}",
                        channel_id=ch,
                        requested_metrics=_metrics_a(),
                    ),
                )
                return (label, "ok")
            except QuotaExhaustedError:
                return (label, "exhausted")

    with ThreadPoolExecutor(max_workers=5) as pool:
        outcomes = [f.result(timeout=_THREAD_TIMEOUT_SECONDS) for f in [pool.submit(_worker, i) for i in range(5)]]
    ch1_ok = sum(1 for lbl, st in outcomes if lbl == "ch1" and st == "ok")
    ch2_ok = sum(1 for lbl, st in outcomes if lbl == "ch2" and st == "ok")
    _assert(ch1_ok == 2 and ch2_ok == 1, f"Scenario 4 mismatch: ch1_ok={ch1_ok}, ch2_ok={ch2_ok}, {outcomes}")


def scenario_05_concurrent_identical_requests_are_idempotent(engine: Engine) -> None:
    """5. Four concurrent workers sending the exact same request_key create only 1 row per metric."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(global_rpd=5))
    barrier = threading.Barrier(4, timeout=_BARRIER_TIMEOUT_SECONDS)
    shared_pa = uuid.uuid4()

    def _worker() -> tuple[bool, tuple[uuid.UUID, ...]]:
        with factory() as db:
            barrier.wait()
            res = svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id="s5-shared-op",
                    physical_attempt_id=shared_pa,
                    request_key="s5-identical-rk",
                    requested_metrics=_metrics_a(),
                ),
            )
            return res.idempotent_replay, tuple(r.id for r in res.rows)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [f.result(timeout=_THREAD_TIMEOUT_SECONDS) for f in [pool.submit(_worker) for _ in range(4)]]

    replays = [r[0] for r in results]
    id_sets = {r[1] for r in results}
    _assert(replays.count(False) == 1 and replays.count(True) == 3, f"Scenario 5 replay mismatch: {replays}")
    _assert(len(id_sets) == 1 and len(next(iter(id_sets))) == 3, f"Scenario 5 row-id mismatch: {id_sets}")


def scenario_06_failed_multi_metric_leaves_no_partial_rows(engine: Engine) -> None:
    """6. When 3rd metric fails (TPM > limit), zero partial rows persist in api_usage."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(global_rpd=10, model_a_rpm=5, model_a_tpm=1_000))
    with factory() as db:
        try:
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id="s6-op",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="s6-rk",
                    requested_metrics=(
                        MetricUsageRequest(ApiUsageMetric.RPM, 1),
                        MetricUsageRequest(ApiUsageMetric.RPD, 1),
                        MetricUsageRequest(ApiUsageMetric.TPM, 1_500),
                    ),
                ),
            )
        except QuotaExhaustedError:
            pass
        else:
            raise VerificationError("Expected Scenario 6 multi-metric reservation to fail on TPM.")

        count = db.execute(select(ApiUsage).where(ApiUsage.request_key == "s6-rk")).scalars().all()
        _assert(len(count) == 0, f"Expected 0 partial rows, found {len(count)}.")


def scenario_07_opposite_metric_order_no_deadlock(engine: Engine) -> None:
    """7. Concurrent workers passing opposite metric orders acquire sorted locks without deadlock."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(global_rpd=10, model_a_rpm=10, model_a_tpm=50_000))
    barrier = threading.Barrier(4, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _worker(idx: int) -> int:
        metrics = (
            (
                MetricUsageRequest(ApiUsageMetric.RPM, 1),
                MetricUsageRequest(ApiUsageMetric.RPD, 1),
                MetricUsageRequest(ApiUsageMetric.TPM, 1_000),
            )
            if idx % 2 == 0
            else (
                MetricUsageRequest(ApiUsageMetric.TPM, 1_000),
                MetricUsageRequest(ApiUsageMetric.RPD, 1),
                MetricUsageRequest(ApiUsageMetric.RPM, 1),
            )
        )
        with factory() as db:
            barrier.wait()
            res = svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id=f"s7-op-{idx}",
                    physical_attempt_id=uuid.uuid4(),
                    request_key=f"s7-rk-{idx}",
                    requested_metrics=metrics,
                ),
            )
            return len(res.rows)

    with ThreadPoolExecutor(max_workers=4) as pool:
        counts = [f.result(timeout=_THREAD_TIMEOUT_SECONDS) for f in [pool.submit(_worker, i) for i in range(4)]]
    _assert(counts == [3, 3, 3, 3], f"Scenario 7 mismatch: {counts}")


def scenario_08_committed_dispatch_marker_survives_connection_loss(engine: Engine) -> None:
    """8. Committed dispatching marker survives abrupt session/connection disposal."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry())
    pa = uuid.uuid4()

    with factory() as db1:
        svc.reserve_quota(
            db1,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s8-op",
                physical_attempt_id=pa,
                request_key="s8-rk",
                requested_metrics=_metrics_a(),
            ),
        )
        disp = svc.mark_dispatching(
            db1,
            MarkDispatchingCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                physical_attempt_id=pa,
                request_key="s8-rk",
            ),
        )
        db1.invalidate()  # Simulate abrupt worker crash / dropped socket

    with factory() as db2:
        rows = list(db2.scalars(select(ApiUsage).where(ApiUsage.request_key == "s8-rk")))
        _assert(len(rows) == 3, f"Expected 3 rows, got {len(rows)}")
        _assert(all(r.state == ApiUsageState.DISPATCHING.value for r in rows), "Expected all dispatching.")
        _assert(all(r.dispatched_at == disp.dispatched_at for r in rows), "dispatched_at mismatch after reconnect.")


def scenario_09_stale_dispatching_becomes_unknown_and_stays_counted(engine: Engine) -> None:
    """9. Stale dispatching rows become unknown via sweep and remain conservatively counted."""
    t0 = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)
    clock = [t0]
    factory = _make_factory(engine)
    svc = QuotaService(
        _base_registry(global_rpd=1, stale_dispatch_seconds=60),
        now_fn=lambda: clock[0],
    )
    pa = uuid.uuid4()
    with factory() as db:
        svc.reserve_quota(
            db,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s9-op",
                physical_attempt_id=pa,
                request_key="s9-rk",
                requested_metrics=_metrics_a(),
            ),
        )
        svc.mark_dispatching(
            db,
            MarkDispatchingCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                physical_attempt_id=pa,
                request_key="s9-rk",
            ),
        )
        clock[0] = t0 + timedelta(seconds=65)
        sweep = svc.reconcile_stale_reservations(db, provider="gemini", quota_scope="ci_gemini_project")
        _assert(
            sweep.unknown_dispatching_count == 3 and sweep.unknown_attempts_count == 1,
            f"Expected 3 unknown rows / 1 attempt, got {sweep}",
        )

        try:
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id="s9-op-2",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="s9-rk-2",
                    requested_metrics=_metrics_a(),
                ),
            )
        except QuotaExhaustedError:
            pass
        else:
            raise VerificationError("Expected unknown row to stay counted and block new reservation.")


def scenario_10_released_reservation_returns_capacity(engine: Engine) -> None:
    """10. Releasing a pre-dispatch reservation safely frees capacity for another worker."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(global_rpd=1))
    pa1 = uuid.uuid4()

    with factory() as db1:
        svc.reserve_quota(
            db1,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s10-op-1",
                physical_attempt_id=pa1,
                request_key="s10-rk-1",
                requested_metrics=_metrics_a(),
            ),
        )
        svc.release_quota_before_dispatch(
            db1,
            ReleaseQuotaCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                physical_attempt_id=pa1,
                request_key="s10-rk-1",
                reason="pre_send_cancel",
            ),
        )

    with factory() as db2:
        res2 = svc.reserve_quota(
            db2,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s10-op-2",
                physical_attempt_id=uuid.uuid4(),
                request_key="s10-rk-2",
                requested_metrics=_metrics_a(),
            ),
        )
        _assert(len(res2.rows) == 3, "Expected released slot to be reusable across all 3 metrics.")


def scenario_11_confirm_racing_against_cleanup_preserves_actual_usage(engine: Engine) -> None:
    """11. Confirmation racing against stale cleanup preserves actual confirmed units."""
    t0 = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)
    clock = [t0]
    factory = _make_factory(engine)
    svc = QuotaService(
        _base_registry(model_a_tpm=10_000, stale_dispatch_seconds=30),
        now_fn=lambda: clock[0],
    )
    pa = uuid.uuid4()
    with factory() as db:
        svc.reserve_quota(
            db,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s11-op",
                physical_attempt_id=pa,
                request_key="s11-rk",
                requested_metrics=_metrics_a(tpm=1_000),
            ),
        )
        svc.mark_dispatching(
            db,
            MarkDispatchingCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                physical_attempt_id=pa,
                request_key="s11-rk",
            ),
        )

    clock[0] = t0 + timedelta(seconds=45)
    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _confirm() -> str:
        with factory() as db:
            barrier.wait()
            svc.confirm_quota(
                db,
                ConfirmQuotaCommand(
                    provider="gemini",
                    quota_scope="ci_gemini_project",
                    physical_attempt_id=pa,
                    request_key="s11-rk",
                    actual_units_by_metric={ApiUsageMetric.TPM: 2_345},
                    provider_status_code=200,
                ),
            )
            return "confirmed"

    def _sweep() -> str:
        with factory() as db:
            barrier.wait()
            svc.reconcile_stale_reservations(db, provider="gemini", quota_scope="ci_gemini_project")
            return "swept"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_confirm)
        f2 = pool.submit(_sweep)
        _assert(f1.result(timeout=_THREAD_TIMEOUT_SECONDS) == "confirmed", "Confirm failed in race.")
        _assert(f2.result(timeout=_THREAD_TIMEOUT_SECONDS) == "swept", "Sweep failed in race.")

    with factory() as db_verify:
        rows = list(db_verify.scalars(select(ApiUsage).where(ApiUsage.request_key == "s11-rk")))
        _assert(len(rows) == 3, f"Expected 3 rows, got {len(rows)}")
        _assert(all(r.state == ApiUsageState.CONFIRMED.value for r in rows), "Expected all confirmed.")
        tpm_row = next(r for r in rows if r.metric == "tpm")
        _assert(tpm_row.units_confirmed == 2_345, f"Expected actual units 2345, got {tpm_row.units_confirmed}")


def scenario_12_concurrent_dispatch_never_authorizes_duplicate_send(engine: Engine) -> None:
    """12. Four concurrent mark_dispatching calls on one reservation authorize strictly 1 send."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry())
    pa = uuid.uuid4()
    with factory() as db:
        svc.reserve_quota(
            db,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s12-op",
                physical_attempt_id=pa,
                request_key="s12-rk",
                requested_metrics=_metrics_a(),
            ),
        )

    barrier = threading.Barrier(4, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _dispatch() -> str:
        with factory() as db:
            barrier.wait()
            try:
                svc.mark_dispatching(
                    db,
                    MarkDispatchingCommand(
                        provider="gemini",
                        quota_scope="ci_gemini_project",
                        physical_attempt_id=pa,
                        request_key="s12-rk",
                    ),
                )
                return "dispatched"
            except QuotaStateTransitionError:
                return "rejected"

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = [f.result(timeout=_THREAD_TIMEOUT_SECONDS) for f in [pool.submit(_dispatch) for _ in range(4)]]
    _assert(
        outcomes.count("dispatched") == 1 and outcomes.count("rejected") == 3,
        f"Scenario 12 duplicate dispatch guard failed: {outcomes}",
    )


def scenario_13_delayed_dispatch_cannot_bypass_rolling_limit(engine: Engine) -> None:
    """13. Exact Section 11 rolling regression with inclusive >= cutoff on live PostgreSQL 17."""
    t0 = datetime(2027, 1, 15, 12, 0, 0, tzinfo=UTC)
    clock = [t0]
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(model_a_rpm=2, ttl_seconds=120), now_fn=lambda: clock[0])

    with factory() as db:
        pa_a = uuid.uuid4()
        svc.reserve_quota(
            db,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s13-a",
                physical_attempt_id=pa_a,
                request_key="s13-rk-a",
                requested_metrics=_metrics_a(),
            ),
        )
        clock[0] = t0 + timedelta(seconds=10)
        pa_b = uuid.uuid4()
        svc.reserve_quota(
            db,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s13-b",
                physical_attempt_id=pa_b,
                request_key="s13-rk-b",
                requested_metrics=_metrics_a(),
            ),
        )
        svc.mark_dispatching(
            db,
            MarkDispatchingCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                physical_attempt_id=pa_b,
                request_key="s13-rk-b",
            ),
        )
        clock[0] = t0 + timedelta(seconds=55)
        svc.mark_dispatching(
            db,
            MarkDispatchingCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                physical_attempt_id=pa_a,
                request_key="s13-rk-a",
            ),
        )
        clock[0] = t0 + timedelta(seconds=65)
        try:
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id="s13-c",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="s13-rk-c-blocked",
                    requested_metrics=_metrics_a(),
                ),
            )
        except QuotaExhaustedError:
            pass
        else:
            raise VerificationError("Worker C bypassed rolling RPM limit at 01:05!")

        # Inclusive >= cutoff at 01:10.000000 still includes B@00:10
        clock[0] = t0 + timedelta(seconds=70)
        try:
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id="s13-c",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="s13-rk-c-exact",
                    requested_metrics=_metrics_a(),
                ),
            )
        except QuotaExhaustedError:
            pass
        else:
            raise VerificationError("Worker C bypassed inclusive >= rolling cutoff at 01:10.000000!")

        # 01:10.000001 -> B@00:10 aged out cleanly
        clock[0] = t0 + timedelta(seconds=70, microseconds=1)
        res_c = svc.reserve_quota(
            db,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s13-c",
                physical_attempt_id=uuid.uuid4(),
                request_key="s13-rk-c-ok",
                requested_metrics=_metrics_a(),
            ),
        )
        _assert(len(res_c.rows) == 3, "Expected Worker C to succeed at 01:10.000001.")


def scenario_14_calendar_rollover_cannot_bypass_new_day_cap(engine: Engine) -> None:
    """14. Pre-midnight reservation crossing PT midnight fails closed & releases when Day 2 is full."""
    before_mid = datetime(2027, 1, 16, 7, 59, 50, tzinfo=UTC)
    after_mid = datetime(2027, 1, 16, 8, 0, 10, tzinfo=UTC)
    clock = [before_mid]
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(global_rpd=1), now_fn=lambda: clock[0])

    with factory() as db:
        pa_day1 = uuid.uuid4()
        svc.reserve_quota(
            db,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s14-day1",
                physical_attempt_id=pa_day1,
                request_key="s14-rk-day1",
                requested_metrics=_metrics_a(),
            ),
        )
        clock[0] = after_mid
        svc.reserve_quota(
            db,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s14-day2",
                physical_attempt_id=uuid.uuid4(),
                request_key="s14-rk-day2",
                requested_metrics=_metrics_a(),
            ),
        )
        try:
            svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="ci_gemini_project",
                    physical_attempt_id=pa_day1,
                    request_key="s14-rk-day1",
                ),
            )
        except QuotaExhaustedError:
            pass
        else:
            raise VerificationError("Expected Day 1 rollover reservation to fail when Day 2 is full.")

        rows = list(db.scalars(select(ApiUsage).where(ApiUsage.request_key == "s14-rk-day1")))
        _assert(len(rows) == 3 and all(r.state == ApiUsageState.RELEASED.value for r in rows), "Expected all released.")


def scenario_15_job_and_attempt_deletion_preserve_quota_history(engine: Engine) -> None:
    """15. Purging expired terminal job+attempt preserves api_usage with SET NULL references."""
    uid, (ch1,) = _seed_owner_and_channels(engine, count=1)
    now = datetime.now(UTC)
    old_ts = now - timedelta(days=45)
    with engine.begin() as conn:
        jid = conn.execute(
            text(
                "INSERT INTO jobs (channel_id, created_by_user_id, job_type, status, "
                "idempotency_key, request_fingerprint, attempt_count, created_at, started_at, completed_at) "
                "VALUES (:c, :u, 'mock_noop', 'completed', 's15-job', :fp, 1, :t, :t, :t) RETURNING id"
            ),
            {"c": ch1, "u": uid, "fp": "c" * 64, "t": old_ts},
        ).scalar_one()
        aid = conn.execute(
            text(
                "INSERT INTO job_attempts (job_id, channel_id, attempt_number, worker_id, "
                "worker_name, lease_token, status, started_at, finished_at, duration_ms, created_at) "
                "VALUES (:j, :c, 1, 'ci-w', 'ci-w', gen_random_uuid(), 'succeeded', :t, :t, 5, :t) RETURNING id"
            ),
            {"j": jid, "c": ch1, "t": old_ts},
        ).scalar_one()

    factory = _make_factory(engine)
    svc = QuotaService(_base_registry())
    pa = uuid.uuid4()
    with factory() as db:
        svc.reserve_quota(
            db,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s15-op",
                physical_attempt_id=pa,
                request_key="s15-rk",
                channel_id=ch1,
                job_id=jid,
                job_attempt_id=aid,
                requested_metrics=_metrics_a(),
            ),
        )
        svc.mark_dispatching(
            db,
            MarkDispatchingCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                physical_attempt_id=pa,
                request_key="s15-rk",
            ),
        )
        svc.confirm_quota(
            db,
            ConfirmQuotaCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                physical_attempt_id=pa,
                request_key="s15-rk",
                provider_status_code=200,
            ),
        )

    lifecycle = JobLifecycleService()
    with factory() as db_purge:
        res = lifecycle.purge_expired_terminal_jobs(db_purge, retention_days=30, batch_size=50)
        db_purge.commit()
    _assert(res.deleted_jobs_count == 1 and res.deleted_attempts_count == 1, f"Purge failed: {res}")

    with factory() as db_check:
        rows = list(db_check.scalars(select(ApiUsage).where(ApiUsage.request_key == "s15-rk")))
        _assert(len(rows) == 3, f"Expected 3 quota history rows, got {len(rows)}")
        _assert(all(r.job_id is None and r.job_attempt_id is None for r in rows), "Expected SET NULL on job refs.")
        _assert(all(r.state == ApiUsageState.CONFIRMED.value for r in rows), "Expected quota history preserved.")


def scenario_16_provider_cooldowns_visible_across_independent_workers(engine: Engine) -> None:
    """16. Durable 429 cooldown & HTTP 402 block written by Worker 1 block independent Worker 2."""
    factory = _make_factory(engine)
    svc_w1 = QuotaService(_base_registry())
    svc_w2 = QuotaService(_base_registry())

    with factory() as db1:
        svc_w1.record_provider_cooldown(
            db1,
            RecordProviderCooldownCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                http_status_code=429,
                retry_after_header="180",
                reason="rate_limited",
            ),
        )

    with factory() as db2:
        try:
            svc_w2.reserve_quota(
                db2,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id="s16-op-429",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="s16-rk-429",
                    requested_metrics=_metrics_a(),
                ),
            )
        except ProviderCooldownActiveError:
            pass
        else:
            raise VerificationError("Worker 2 did not observe Worker 1 durable 429 cooldown!")

    with factory() as db1_402:
        svc_w1.record_provider_cooldown(
            db1_402,
            RecordProviderCooldownCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                http_status_code=402,
            ),
        )

    with factory() as db2_402:
        try:
            svc_w2.reserve_quota(
                db2_402,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-b",
                    logical_operation_id="s16-op-402",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="s16-rk-402",
                    requested_metrics=_metrics_b(),
                ),
            )
        except ProviderBillingBlockedError:
            pass
        else:
            raise VerificationError("Worker 2 did not observe Worker 1 durable HTTP 402 block!")


# ---------------------------------------------------------------------------
# VF-049A Hardening PostgreSQL 17 Scenarios (17 through 30)
# ---------------------------------------------------------------------------


def scenario_17_zero_budget_omission_rejection(engine: Engine) -> None:
    """17. Zero global RPD cannot be bypassed by omitting RPD or passing 0 units."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(global_rpd=0, global_margin=0, model_a_rpm=5))
    with factory() as db:
        try:
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id="s17-omit",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="s17-rk-omit",
                    requested_metrics=(
                        MetricUsageRequest(ApiUsageMetric.RPM, 1),
                        MetricUsageRequest(ApiUsageMetric.TPM, 100),
                    ),
                ),
            )
        except QuotaValidationError:
            pass
        else:
            raise VerificationError("Scenario 17: omitting global RPD should raise QuotaValidationError.")

        try:
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id="s17-full",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="s17-rk-full",
                    requested_metrics=_metrics_a(),
                ),
            )
        except QuotaExhaustedError:
            pass
        else:
            raise VerificationError("Scenario 17: zero global RPD should raise QuotaExhaustedError.")

        rows = list(db.scalars(select(ApiUsage.id)))
        _assert(len(rows) == 0, f"Scenario 17 expected 0 persisted rows, got {len(rows)}.")


def scenario_18_mandatory_global_metric_enforcement(engine: Engine) -> None:
    """18. Mandatory global metric, model metric, and channel_id enforcement on PG17."""
    _, (ch1,) = _seed_owner_and_channels(engine, count=1)
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(global_rpd=10, global_ch_cap=3))
    with factory() as db:
        # Missing global RPD rejected
        try:
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id="s18-no-rpd",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="s18-rk-no-rpd",
                    channel_id=ch1,
                    requested_metrics=(
                        MetricUsageRequest(ApiUsageMetric.RPM, 1),
                        MetricUsageRequest(ApiUsageMetric.TPM, 100),
                    ),
                ),
            )
        except QuotaValidationError:
            pass
        else:
            raise VerificationError("Scenario 18: missing mandatory global RPD was accepted.")

        # Missing channel_id when channel_fairness_cap configured rejected
        try:
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id="s18-no-ch",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="s18-rk-no-ch",
                    channel_id=None,
                    requested_metrics=_metrics_a(),
                ),
            )
        except QuotaValidationError:
            pass
        else:
            raise VerificationError("Scenario 18: missing required channel_id was accepted.")

        _assert(len(list(db.scalars(select(ApiUsage.id)))) == 0, "Scenario 18 expected 0 rows.")


def scenario_19_manual_dispatch_transaction_rejection(engine: Engine) -> None:
    """19. mark_dispatching rejects auto_commit=False, ambient tx, nested SAVEPOINT, and external Connection tx."""
    factory = _make_factory(engine)
    reg = _base_registry()
    svc = QuotaService(reg)
    svc_manual = QuotaService(reg, auto_commit=False)
    pa = uuid.uuid4()

    with factory() as db:
        svc.reserve_quota(
            db,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s19-op",
                physical_attempt_id=pa,
                request_key="s19-rk",
                requested_metrics=_metrics_a(),
            ),
        )

    cmd = MarkDispatchingCommand(
        provider="gemini",
        quota_scope="ci_gemini_project",
        physical_attempt_id=pa,
        request_key="s19-rk",
    )

    # auto_commit=False rejected
    with factory() as db:
        try:
            svc_manual.mark_dispatching(db, cmd)
        except QuotaConfigurationError:
            pass
        else:
            raise VerificationError("Scenario 19: auto_commit=False dispatch was accepted.")

    # Ambient transaction rejected without committing caller write
    with factory() as db:
        db.execute(
            text(
                "INSERT INTO users (email, password_hash) "
                "VALUES ('s19-ambient@example.invalid', 'h')"
            )
        )
        try:
            svc.mark_dispatching(db, cmd)
        except QuotaStateTransitionError:
            pass
        else:
            raise VerificationError("Scenario 19: ambient outer transaction dispatch was accepted.")
        db.rollback()
        user_cnt = db.execute(text("SELECT COUNT(*) FROM users")).scalar_one()
        _assert(int(user_cnt) == 0, "Scenario 19: ambient caller write leaked into commit!")

    # Nested SAVEPOINT rejected
    with factory() as db:
        with db.begin():
            with db.begin_nested():
                try:
                    svc.mark_dispatching(db, cmd)
                except QuotaStateTransitionError:
                    pass
                else:
                    raise VerificationError("Scenario 19: nested SAVEPOINT dispatch was accepted.")

    # External Connection transaction rejected
    with engine.connect() as conn:
        tx = conn.begin()
        try:
            with Session(bind=conn, autoflush=False, expire_on_commit=False) as db:
                try:
                    svc.mark_dispatching(db, cmd)
                except QuotaStateTransitionError:
                    pass
                else:
                    raise VerificationError("Scenario 19: external Connection transaction dispatch was accepted.")
        finally:
            tx.rollback()

    with factory() as db_verify:
        states = set(db_verify.scalars(select(ApiUsage.state).where(ApiUsage.request_key == "s19-rk")))
        _assert(states == {"reserved"}, f"Scenario 19 expected reserved state untouched, got {states}")


def scenario_20_midnight_rollover_lock_order_regression(engine: Engine) -> None:
    """20. Concurrent pre-midnight rollover dispatch vs post-midnight reserve -> ZERO 40P01 deadlock."""
    before_mid = datetime(2027, 1, 4, 7, 59, 59, tzinfo=UTC)
    after_mid = datetime(2027, 1, 4, 8, 0, 0, tzinfo=UTC)
    factory = _make_factory(engine)
    reg = _base_registry(global_rpd=10, model_a_rpd=10, model_a_rpm=20, model_a_tpm=100_000)

    for iteration in range(4):
        pa_roll = uuid.uuid4()
        rk_roll = f"s20-roll-{iteration}"
        with factory() as db_seed:
            QuotaService(reg, now_fn=lambda: before_mid).reserve_quota(
                db_seed,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id=f"s20-op-roll-{iteration}",
                    physical_attempt_id=pa_roll,
                    request_key=rk_roll,
                    requested_metrics=_metrics_a(),
                ),
            )

        barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

        def _dispatch_across_midnight(pa: uuid.UUID = pa_roll, rk: str = rk_roll) -> bool:
            svc_d = QuotaService(reg, now_fn=lambda: after_mid)
            with factory() as db:
                barrier.wait()
                res = svc_d.mark_dispatching(
                    db,
                    MarkDispatchingCommand(
                        provider="gemini",
                        quota_scope="ci_gemini_project",
                        physical_attempt_id=pa,
                        request_key=rk,
                    ),
                )
                return res.rolled_over_bucket

        def _reserve_after_midnight(it: int = iteration) -> int:
            svc_r = QuotaService(reg, now_fn=lambda: after_mid)
            with factory() as db:
                barrier.wait()
                res = svc_r.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="ci-flash-a",
                        logical_operation_id=f"s20-op-day2-{it}",
                        physical_attempt_id=uuid.uuid4(),
                        request_key=f"s20-day2-{it}",
                        requested_metrics=_metrics_a(),
                    ),
                )
                return len(res.rows)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_d = pool.submit(_dispatch_across_midnight)
            f_r = pool.submit(_reserve_after_midnight)
            rolled = f_d.result(timeout=_THREAD_TIMEOUT_SECONDS)
            reserved_rows = f_r.result(timeout=_THREAD_TIMEOUT_SECONDS)
        _assert(rolled is True, f"Scenario 20 iteration {iteration}: expected bucket rollover.")
        _assert(reserved_rows == 3, f"Scenario 20 iteration {iteration}: expected 3 rows.")


def scenario_21_atomic_multi_metric_stale_cleanup(engine: Engine) -> None:
    """21. batch_size=1 sweeps 1 complete 3-row reserved attempt + 1 complete 3-row dispatching attempt atomically."""
    t0 = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)
    clock = [t0]
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(ttl_seconds=60, stale_dispatch_seconds=60), now_fn=lambda: clock[0])

    with factory() as db:
        for idx in range(2):
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id=f"s21-res-{idx}",
                    physical_attempt_id=uuid.uuid4(),
                    request_key=f"s21-rk-res-{idx}",
                    requested_metrics=_metrics_a(),
                ),
            )
        for idx in range(2):
            pa = uuid.uuid4()
            rk = f"s21-rk-disp-{idx}"
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id=f"s21-disp-{idx}",
                    physical_attempt_id=pa,
                    request_key=rk,
                    requested_metrics=_metrics_a(),
                ),
            )
            svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="ci_gemini_project",
                    physical_attempt_id=pa,
                    request_key=rk,
                ),
            )

        clock[0] = t0 + timedelta(seconds=120)
        s1 = svc.reconcile_stale_reservations(db, provider="gemini", batch_size=1)
        _assert(
            s1.expired_attempts_count == 1 and s1.expired_reserved_count == 3,
            f"Scenario 21 reserved sweep mismatch: {s1}",
        )
        _assert(
            s1.unknown_attempts_count == 1 and s1.unknown_dispatching_count == 3,
            f"Scenario 21 dispatching sweep mismatch: {s1}",
        )

        # Verify ZERO attempt splitting across all 4 attempts
        for rk in ("s21-rk-res-0", "s21-rk-res-1", "s21-rk-disp-0", "s21-rk-disp-1"):
            states = set(db.scalars(select(ApiUsage.state).where(ApiUsage.request_key == rk)))
            _assert(len(states) == 1, f"Scenario 21 split detected for {rk}: {states}")


def scenario_22_locked_sibling_row_during_cleanup(engine: Engine) -> None:
    """22. When Connection 1 holds FOR UPDATE on 1 sibling row, Sweeper skips the entire attempt without splitting."""
    t0 = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)
    clock = [t0]
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(ttl_seconds=60), now_fn=lambda: clock[0])

    with factory() as db_seed:
        for rk in ("s22-rk-locked", "s22-rk-free"):
            svc.reserve_quota(
                db_seed,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id=f"op-{rk}",
                    physical_attempt_id=uuid.uuid4(),
                    request_key=rk,
                    requested_metrics=_metrics_a(),
                ),
            )

    clock[0] = t0 + timedelta(seconds=120)

    # Connection 1 locks ONLY ONE sibling row (metric='tpm') of s22-rk-locked
    with engine.connect() as conn_lock:
        tx_lock = conn_lock.begin()
        try:
            locked_id = conn_lock.execute(
                text(
                    "SELECT id FROM api_usage "
                    "WHERE request_key = 's22-rk-locked' AND metric = 'tpm' "
                    "FOR UPDATE"
                )
            ).scalar_one()
            _assert(locked_id is not None, "Scenario 22 failed to lock sibling row.")

            # Connection 2 sweeps -> MUST NOT hang and MUST skip ALL 3 rows of s22-rk-locked
            with factory() as db_sweep:
                sw = svc.reconcile_stale_reservations(db_sweep, provider="gemini", batch_size=10)
                _assert(
                    sw.expired_attempts_count == 1 and sw.expired_reserved_count == 3,
                    f"Scenario 22 expected strictly 1 free attempt expired (3 rows), got {sw}",
                )
        finally:
            tx_lock.rollback()

    with factory() as db_check:
        states_locked = set(db_check.scalars(select(ApiUsage.state).where(ApiUsage.request_key == "s22-rk-locked")))
        states_free = set(db_check.scalars(select(ApiUsage.state).where(ApiUsage.request_key == "s22-rk-free")))
        _assert(states_locked == {"reserved"}, f"Scenario 22 locked attempt was partially modified: {states_locked}")
        _assert(states_free == {"expired"}, f"Scenario 22 free attempt not expired: {states_free}")

        # After lock release, next sweep expires s22-rk-locked completely
        sw2 = svc.reconcile_stale_reservations(db_check, provider="gemini", batch_size=10)
        _assert(sw2.expired_attempts_count == 1 and sw2.expired_reserved_count == 3, f"Scenario 22 post-unlock: {sw2}")


def scenario_23_two_concurrent_sweepers(engine: Engine) -> None:
    """23. Two concurrent sweepers racing over 8 multi-metric attempts -> zero deadlocks, zero splits."""
    t0 = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)
    clock = [t0]
    factory = _make_factory(engine)
    svc = QuotaService(
        _base_registry(global_rpd=30, model_a_rpm=30, model_a_tpm=100_000, ttl_seconds=60, stale_dispatch_seconds=60),
        now_fn=lambda: clock[0],
    )

    with factory() as db_seed:
        for i in range(4):
            svc.reserve_quota(
                db_seed,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id=f"s23-r-{i}",
                    physical_attempt_id=uuid.uuid4(),
                    request_key=f"s23-rk-r-{i}",
                    requested_metrics=_metrics_a(),
                ),
            )
        for i in range(4):
            pa = uuid.uuid4()
            rk = f"s23-rk-d-{i}"
            svc.reserve_quota(
                db_seed,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id=f"s23-d-{i}",
                    physical_attempt_id=pa,
                    request_key=rk,
                    requested_metrics=_metrics_a(),
                ),
            )
            svc.mark_dispatching(
                db_seed,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="ci_gemini_project",
                    physical_attempt_id=pa,
                    request_key=rk,
                ),
            )

    clock[0] = t0 + timedelta(seconds=120)
    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _sweeper() -> tuple[int, int]:
        total_exp = 0
        total_unk = 0
        with factory() as db:
            barrier.wait()
            for _ in range(6):
                res = svc.reconcile_stale_reservations(db, provider="gemini", batch_size=2)
                total_exp += res.expired_reserved_count
                total_unk += res.unknown_dispatching_count
                if res.expired_reserved_count == 0 and res.unknown_dispatching_count == 0:
                    break
        return total_exp, total_unk

    with ThreadPoolExecutor(max_workers=2) as pool:
        totals = [f.result(timeout=_THREAD_TIMEOUT_SECONDS) for f in [pool.submit(_sweeper) for _ in range(2)]]

    sum_exp = sum(t[0] for t in totals)
    sum_unk = sum(t[1] for t in totals)
    _assert(sum_exp == 12 and sum_unk == 12, f"Scenario 23 total mismatch: {totals}")
    with factory() as db_verify:
        for i in range(4):
            st_r = set(db_verify.scalars(select(ApiUsage.state).where(ApiUsage.request_key == f"s23-rk-r-{i}")))
            st_d = set(db_verify.scalars(select(ApiUsage.state).where(ApiUsage.request_key == f"s23-rk-d-{i}")))
            _assert(st_r == {"expired"} and st_d == {"unknown"}, f"Scenario 23 split/incomplete: {st_r}, {st_d}")


def scenario_24_cross_model_http_402_blocking(engine: Engine) -> None:
    """24. HTTP 402 recorded on ci-flash-a blocks sibling ci-flash-b and ignores single-model clear."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry())

    with factory() as db1:
        svc.record_provider_cooldown(
            db1,
            RecordProviderCooldownCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                model_id="ci-flash-a",
                http_status_code=402,
            ),
        )

    with factory() as db2:
        elig_b = svc.evaluate_provider_eligibility(db2, provider="gemini", model_id="ci-flash-b")
        _assert(elig_b.billing_required_blocked and not elig_b.eligible, f"Scenario 24 sibling not blocked: {elig_b}")
        # Single-model clear cannot lift provider-wide 402
        svc.clear_provider_block(
            db2,
            provider="gemini",
            quota_scope="ci_gemini_project",
            model_id="ci-flash-a",
            reason="operator_review_cleared",
        )
        elig_b_still = svc.evaluate_provider_eligibility(db2, provider="gemini", model_id="ci-flash-b")
        _assert(elig_b_still.billing_required_blocked, "Scenario 24 single-model clear cleared 402!")
        # Provider-wide clear restores eligibility
        svc.clear_provider_block(
            db2,
            provider="gemini",
            quota_scope="ci_gemini_project",
            model_id="",
            reason="verified_free_project_config",
        )
        elig_b_ok = svc.evaluate_provider_eligibility(db2, provider="gemini", model_id="ci-flash-b")
        _assert(elig_b_ok.eligible, "Scenario 24 provider-wide clear did not restore eligibility.")


def scenario_25_long_retry_after_preservation_across_workers(engine: Engine) -> None:
    """25. Multi-day Retry-After (172800s = 48h) survives across independent workers without 24h truncation."""
    t0 = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)
    factory = _make_factory(engine)
    reg = _base_registry()

    with factory() as db1:
        QuotaService(reg, now_fn=lambda: t0).record_provider_cooldown(
            db1,
            RecordProviderCooldownCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                http_status_code=429,
                retry_after_header="172800",
            ),
        )

    with factory() as db2:
        svc_25h = QuotaService(reg, now_fn=lambda: t0 + timedelta(hours=25))
        try:
            svc_25h.reserve_quota(
                db2,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id="s25-25h",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="s25-rk-25h",
                    requested_metrics=_metrics_a(),
                ),
            )
        except ProviderCooldownActiveError:
            pass
        else:
            raise VerificationError("Scenario 25: 48h Retry-After was truncated before +25h!")

    with factory() as db3:
        svc_48h = QuotaService(reg, now_fn=lambda: t0 + timedelta(hours=48, seconds=1))
        res = svc_48h.reserve_quota(
            db3,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s25-48h",
                physical_attempt_id=uuid.uuid4(),
                request_key="s25-rk-48h",
                requested_metrics=_metrics_a(),
            ),
        )
        _assert(len(res.rows) == 3, "Scenario 25: expected reservation to succeed after full 48h wait.")


def scenario_26_concurrent_physical_attempt_rekeying(engine: Engine) -> None:
    """26. Two concurrent workers sharing one physical_attempt_id with different request_keys -> 1 ok, 1 conflict."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry())
    shared_pa = uuid.uuid4()
    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _worker(idx: int) -> str:
        with factory() as db:
            barrier.wait()
            try:
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="ci-flash-a",
                        logical_operation_id=f"s26-op-{idx}",
                        physical_attempt_id=shared_pa,
                        request_key=f"s26-rk-{idx}",
                        requested_metrics=_metrics_a(),
                    ),
                )
                return "ok"
            except QuotaIdempotencyConflictError:
                return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [f.result(timeout=_THREAD_TIMEOUT_SECONDS) for f in [pool.submit(_worker, i) for i in range(2)]]
    _assert(outcomes.count("ok") == 1 and outcomes.count("conflict") == 1, f"Scenario 26 mismatch: {outcomes}")

    with factory() as db_verify:
        row_cnt = len(list(db_verify.scalars(select(ApiUsage.id))))
        _assert(row_cnt == 3, f"Scenario 26 expected strictly 3 rows, got {row_cnt}")


def scenario_27_default_session_transaction_release(engine: Engine) -> None:
    """27. Default Session(expire_on_commit=True) leaves in_transaction() == False after every operation."""
    svc = QuotaService(_base_registry())
    pa = uuid.uuid4()

    with Session(engine, expire_on_commit=True) as db:
        res = svc.reserve_quota(
            db,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s27-op",
                physical_attempt_id=pa,
                request_key="s27-rk",
                requested_metrics=_metrics_a(),
            ),
        )
        _assert(not db.in_transaction(), "Scenario 27: transaction left open after reserve_quota.")
        _assert(len(res.rows) == 3 and res.rows[0].state == "reserved", "Scenario 27: DTO unreadable.")

        disp = svc.mark_dispatching(
            db,
            MarkDispatchingCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                physical_attempt_id=pa,
                request_key="s27-rk",
            ),
        )
        _assert(not db.in_transaction(), "Scenario 27: transaction left open after mark_dispatching.")
        _assert(disp.dispatched_at is not None, "Scenario 27: dispatched_at missing.")

        conf = svc.confirm_quota(
            db,
            ConfirmQuotaCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                physical_attempt_id=pa,
                request_key="s27-rk",
                actual_units_by_metric={ApiUsageMetric.TPM: 250},
                provider_status_code=200,
            ),
        )
        _assert(not db.in_transaction(), "Scenario 27: transaction left open after confirm_quota.")
        _assert(any(r.units_confirmed == 250 for r in conf.rows), "Scenario 27: confirmed DTO unreadable.")

        _ = svc.get_quota_snapshot(db, provider="gemini", model_id="ci-flash-a")
        _assert(not db.in_transaction(), "Scenario 27: transaction left open after get_quota_snapshot.")


def scenario_28_confirmation_racing_against_fresh_reservations(engine: Engine) -> None:
    """28. Confirming higher actual TPM serializes cleanly against concurrent reserve_quota via shared scope locks."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry(model_a_tpm=5_000))
    pa = uuid.uuid4()

    with factory() as db_seed:
        svc.reserve_quota(
            db_seed,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s28-op-1",
                physical_attempt_id=pa,
                request_key="s28-rk-1",
                requested_metrics=_metrics_a(tpm=2_000),
            ),
        )
        svc.mark_dispatching(
            db_seed,
            MarkDispatchingCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                physical_attempt_id=pa,
                request_key="s28-rk-1",
            ),
        )

    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _confirm() -> str:
        with factory() as db:
            barrier.wait()
            svc.confirm_quota(
                db,
                ConfirmQuotaCommand(
                    provider="gemini",
                    quota_scope="ci_gemini_project",
                    physical_attempt_id=pa,
                    request_key="s28-rk-1",
                    actual_units_by_metric={ApiUsageMetric.TPM: 4_500},
                    provider_status_code=200,
                ),
            )
            return "confirmed"

    def _reserve() -> str:
        with factory() as db:
            barrier.wait()
            try:
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="ci-flash-a",
                        logical_operation_id="s28-op-2",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="s28-rk-2",
                        requested_metrics=_metrics_a(tpm=2_000),
                    ),
                )
                return "reserved"
            except QuotaExhaustedError:
                return "exhausted"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_c = pool.submit(_confirm)
        f_r = pool.submit(_reserve)
        res_c = f_c.result(timeout=_THREAD_TIMEOUT_SECONDS)
        res_r = f_r.result(timeout=_THREAD_TIMEOUT_SECONDS)
    _assert(res_c == "confirmed", f"Scenario 28 confirm failed: {res_c}")
    _assert(res_r in {"reserved", "exhausted"}, f"Scenario 28 unexpected reserve outcome: {res_r}")

    # Post-race: actual 4500 (or 6500) is durably visible; another 1000 TPM reservation MUST fail!
    with factory() as db_after:
        try:
            svc.reserve_quota(
                db_after,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id="s28-op-3",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="s28-rk-3",
                    requested_metrics=_metrics_a(tpm=1_000),
                ),
            )
        except QuotaExhaustedError:
            pass
        else:
            raise VerificationError("Scenario 28: post-confirm capacity check failed to enforce actual TPM!")


def scenario_29_disabled_provider_after_initial_reservation(engine: Engine) -> None:
    """29. Disabling a provider after initial reservation blocks mark_dispatching and releases pending rows."""
    factory = _make_factory(engine)
    svc_enabled = QuotaService(_base_registry(enabled=True))
    svc_disabled = QuotaService(
        _base_registry(enabled=False, disabled_reason="operator_maintenance_window")
    )
    pa = uuid.uuid4()

    with factory() as db:
        svc_enabled.reserve_quota(
            db,
            ReserveQuotaCommand(
                provider="gemini",
                model_id="ci-flash-a",
                logical_operation_id="s29-op",
                physical_attempt_id=pa,
                request_key="s29-rk",
                requested_metrics=_metrics_a(),
            ),
        )
        try:
            svc_disabled.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="ci_gemini_project",
                    physical_attempt_id=pa,
                    request_key="s29-rk",
                ),
            )
        except ProviderDisabledError:
            pass
        else:
            raise VerificationError("Scenario 29: disabled provider was allowed to dispatch!")

        rows = list(db.scalars(select(ApiUsage).where(ApiUsage.request_key == "s29-rk")))
        _assert(
            len(rows) == 3 and all(r.state == ApiUsageState.RELEASED.value and r.dispatched_at is None for r in rows),
            f"Scenario 29 expected all 3 rows released without dispatch marker, got {[(r.state, r.dispatched_at) for r in rows]}",
        )


def scenario_30_conflicting_retry_identity_under_simultaneous_requests(engine: Engine) -> None:
    """30. Two concurrent workers sending same request_key with different physical_attempt_ids -> 1 ok, 1 conflict."""
    factory = _make_factory(engine)
    svc = QuotaService(_base_registry())
    barrier = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _worker(idx: int) -> str:
        with factory() as db:
            barrier.wait()
            try:
                svc.reserve_quota(
                    db,
                    ReserveQuotaCommand(
                        provider="gemini",
                        model_id="ci-flash-a",
                        logical_operation_id=f"s30-op-{idx}",
                        physical_attempt_id=uuid.uuid4(),
                        request_key="s30-shared-rk",
                        requested_metrics=_metrics_a(),
                    ),
                )
                return "ok"
            except QuotaIdempotencyConflictError:
                return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [f.result(timeout=_THREAD_TIMEOUT_SECONDS) for f in [pool.submit(_worker, i) for i in range(2)]]
    _assert(outcomes.count("ok") == 1 and outcomes.count("conflict") == 1, f"Scenario 30 mismatch: {outcomes}")

    with factory() as db_verify:
        row_cnt = len(list(db_verify.scalars(select(ApiUsage.id))))
        _assert(row_cnt == 3, f"Scenario 30 expected strictly 3 rows, got {row_cnt}")


def scenario_31_mixed_provider_timeout_starvation_prevention(engine: Engine) -> None:
    """31. Six older non-stale Gemini (3600s) attempts never starve a stale YouTube (30s) attempt at batch_size=1."""
    t0 = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)
    clock = [t0]
    factory = _make_factory(engine)
    reg = QuotaPolicyRegistry(
        (
            ProviderQuotaPolicy(
                provider="gemini",
                quota_scope="ci_gemini_slow",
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
                        model_id="ci-flash-a",
                        enabled=True,
                        free_tier_eligible=True,
                        limits=(
                            MetricLimitPolicy(
                                metric=ApiUsageMetric.RPM,
                                limit=50,
                                window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                                window_seconds=60,
                            ),
                            MetricLimitPolicy(
                                metric=ApiUsageMetric.TPM,
                                limit=100_000,
                                window_kind=ApiUsageWindowKind.ROLLING_SECONDS,
                                window_seconds=60,
                            ),
                        ),
                    ),
                ),
                stale_dispatch_timeout_seconds=3600,
            ),
            ProviderQuotaPolicy(
                provider="youtube",
                quota_scope="ci_youtube_fast",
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

    with factory() as db:
        for idx in range(6):
            pa = uuid.uuid4()
            rk = f"s31-gem-{idx}"
            svc.reserve_quota(
                db,
                ReserveQuotaCommand(
                    provider="gemini",
                    quota_scope="ci_gemini_slow",
                    model_id="ci-flash-a",
                    logical_operation_id=f"s31-op-g-{idx}",
                    physical_attempt_id=pa,
                    request_key=rk,
                    requested_metrics=_metrics_a(),
                ),
            )
            svc.mark_dispatching(
                db,
                MarkDispatchingCommand(
                    provider="gemini",
                    quota_scope="ci_gemini_slow",
                    physical_attempt_id=pa,
                    request_key=rk,
                ),
            )

        clock[0] = t0 + timedelta(seconds=60)
        pa_yt = uuid.uuid4()
        svc.reserve_quota(
            db,
            ReserveQuotaCommand(
                provider="youtube",
                quota_scope="ci_youtube_fast",
                model_id="",
                logical_operation_id="s31-op-yt",
                physical_attempt_id=pa_yt,
                request_key="s31-yt-1",
                requested_metrics=(MetricUsageRequest(ApiUsageMetric.QUOTA_UNITS, 1),),
            ),
        )
        svc.mark_dispatching(
            db,
            MarkDispatchingCommand(
                provider="youtube",
                quota_scope="ci_youtube_fast",
                physical_attempt_id=pa_yt,
                request_key="s31-yt-1",
            ),
        )

        clock[0] = t0 + timedelta(seconds=120)
        sw = svc.reconcile_stale_reservations(db, batch_size=1)
        _assert(
            sw.unknown_attempts_count == 1 and sw.unknown_dispatching_count == 1,
            f"Scenario 31 starved YouTube stale attempt: {sw}",
        )
        yt_state = db.execute(
            select(ApiUsage.state).where(ApiUsage.request_key == "s31-yt-1")
        ).scalar_one()
        gem_states = set(
            db.scalars(select(ApiUsage.state).where(ApiUsage.provider == "gemini"))
        )
        _assert(yt_state == ApiUsageState.UNKNOWN.value, f"Expected YouTube unknown, got {yt_state}")
        _assert(gem_states == {ApiUsageState.DISPATCHING.value}, f"Expected Gemini dispatching, got {gem_states}")


def scenario_32_corrupt_persisted_cooldown_and_billing_state_fails_closed(engine: Engine) -> None:
    """32. Corrupted cooldown (missing deadline) and contradictory HTTP 402 audit JSONB fail closed on PG17."""
    t0 = datetime(2027, 1, 15, 18, 0, 0, tzinfo=UTC)
    factory = _make_factory(engine)
    reg = _base_registry()

    # Case A: Record 429 with 45-day Retry-After, then drop 'cooldown_until' key in JSONB
    with factory() as db1:
        QuotaService(reg, now_fn=lambda: t0).record_provider_cooldown(
            db1,
            RecordProviderCooldownCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                http_status_code=429,
                retry_after_header="3888000",
            ),
        )
        db1.execute(
            text(
                "UPDATE audit_logs SET details = details - 'cooldown_until' "
                "WHERE id = (SELECT id FROM audit_logs ORDER BY created_at DESC, id DESC LIMIT 1)"
            )
        )
        db1.commit()

    with factory() as db2:
        svc2 = QuotaService(reg, now_fn=lambda: t0)
        elig_a = svc2.evaluate_provider_eligibility(db2, provider="gemini", model_id="ci-flash-a")
        _assert(
            not elig_a.eligible
            and elig_a.billing_required_blocked
            and elig_a.disabled_reason == "corrupt_provider_quota_state",
            f"Scenario 32A failed open: {elig_a}",
        )
        try:
            svc2.reserve_quota(
                db2,
                ReserveQuotaCommand(
                    provider="gemini",
                    model_id="ci-flash-a",
                    logical_operation_id="s32-op-a",
                    physical_attempt_id=uuid.uuid4(),
                    request_key="s32-rk-a",
                    requested_metrics=_metrics_a(),
                ),
            )
        except ProviderBillingBlockedError:
            pass
        else:
            raise VerificationError("Scenario 32A allowed reservation despite corrupt cooldown state!")

    # Case B: Record HTTP 402, flip billing_required_blocked=false in JSONB without changing action/status
    with factory() as db3:
        QuotaService(reg, now_fn=lambda: t0 + timedelta(seconds=10)).record_provider_cooldown(
            db3,
            RecordProviderCooldownCommand(
                provider="gemini",
                quota_scope="ci_gemini_project",
                model_id="ci-flash-a",
                http_status_code=402,
            ),
        )
        db3.execute(
            text(
                "UPDATE audit_logs SET details = jsonb_set(details, '{billing_required_blocked}', 'false'::jsonb) "
                "WHERE id = (SELECT id FROM audit_logs ORDER BY created_at DESC, id DESC LIMIT 1)"
            )
        )
        db3.commit()

    with factory() as db4:
        svc4 = QuotaService(reg, now_fn=lambda: t0 + timedelta(seconds=10))
        elig_b = svc4.evaluate_provider_eligibility(db4, provider="gemini", model_id="ci-flash-b")
        _assert(
            not elig_b.eligible
            and elig_b.billing_required_blocked
            and elig_b.disabled_reason == "corrupt_provider_quota_state",
            f"Scenario 32B failed open: {elig_b}",
        )
        # Explicit operator clear recovers cleanly
        svc4.clear_provider_block(
            db4,
            provider="gemini",
            quota_scope="ci_gemini_project",
            reason="operator_review_cleared",
        )
        elig_clear = svc4.evaluate_provider_eligibility(db4, provider="gemini", model_id="ci-flash-b")
        _assert(elig_clear.eligible, f"Scenario 32 clear did not restore eligibility: {elig_clear}")


SCENARIOS: tuple[tuple[str, Callable[[Engine], None]], ...] = (
    ("01_two_workers_race_for_last_slot", scenario_01_two_workers_race_for_last_slot),
    ("02_multiple_workers_compete_for_shared_cap", scenario_02_multiple_workers_compete_for_shared_cap),
    ("03_different_models_share_provider_global_limit", scenario_03_different_models_share_provider_global_limit),
    ("04_channels_share_global_limit_and_fairness", scenario_04_channels_share_global_limit_and_respect_channel_fairness),
    ("05_concurrent_identical_requests_idempotent", scenario_05_concurrent_identical_requests_are_idempotent),
    ("06_failed_multi_metric_no_partial_rows", scenario_06_failed_multi_metric_leaves_no_partial_rows),
    ("07_opposite_metric_order_no_deadlock", scenario_07_opposite_metric_order_no_deadlock),
    ("08_dispatch_marker_survives_connection_loss", scenario_08_committed_dispatch_marker_survives_connection_loss),
    ("09_stale_dispatching_becomes_unknown_counted", scenario_09_stale_dispatching_becomes_unknown_and_stays_counted),
    ("10_released_reservation_returns_capacity", scenario_10_released_reservation_returns_capacity),
    ("11_confirm_racing_cleanup_preserves_usage", scenario_11_confirm_racing_against_cleanup_preserves_actual_usage),
    ("12_concurrent_dispatch_no_duplicate_send", scenario_12_concurrent_dispatch_never_authorizes_duplicate_send),
    ("13_delayed_dispatch_rolling_limit", scenario_13_delayed_dispatch_cannot_bypass_rolling_limit),
    ("14_calendar_rollover_day2_cap", scenario_14_calendar_rollover_cannot_bypass_new_day_cap),
    ("15_job_attempt_deletion_preserves_quota", scenario_15_job_and_attempt_deletion_preserve_quota_history),
    ("16_provider_cooldowns_visible_across_workers", scenario_16_provider_cooldowns_visible_across_independent_workers),
    ("17_zero_budget_omission_rejection", scenario_17_zero_budget_omission_rejection),
    ("18_mandatory_global_metric_enforcement", scenario_18_mandatory_global_metric_enforcement),
    ("19_manual_dispatch_transaction_rejection", scenario_19_manual_dispatch_transaction_rejection),
    ("20_midnight_rollover_lock_order_regression", scenario_20_midnight_rollover_lock_order_regression),
    ("21_atomic_multi_metric_stale_cleanup", scenario_21_atomic_multi_metric_stale_cleanup),
    ("22_locked_sibling_row_during_cleanup", scenario_22_locked_sibling_row_during_cleanup),
    ("23_two_concurrent_sweepers", scenario_23_two_concurrent_sweepers),
    ("24_cross_model_http_402_blocking", scenario_24_cross_model_http_402_blocking),
    ("25_long_retry_after_preservation_across_workers", scenario_25_long_retry_after_preservation_across_workers),
    ("26_concurrent_physical_attempt_rekeying", scenario_26_concurrent_physical_attempt_rekeying),
    ("27_default_session_transaction_release", scenario_27_default_session_transaction_release),
    ("28_confirmation_racing_against_fresh_reservations", scenario_28_confirmation_racing_against_fresh_reservations),
    ("29_disabled_provider_after_initial_reservation", scenario_29_disabled_provider_after_initial_reservation),
    ("30_conflicting_retry_identity_under_simultaneous_requests", scenario_30_conflicting_retry_identity_under_simultaneous_requests),
    ("31_mixed_provider_timeout_starvation_prevention", scenario_31_mixed_provider_timeout_starvation_prevention),
    ("32_corrupt_persisted_cooldown_and_billing_state_fails_closed", scenario_32_corrupt_persisted_cooldown_and_billing_state_fails_closed),
)


def main() -> int:
    """Run all 32 isolated PostgreSQL 17 shared quota concurrency scenarios."""
    url = build_ci_database_url(os.environ)
    engine = create_engine(
        url,
        pool_size=8,
        max_overflow=8,
        hide_parameters=True,
        connect_args={"connect_timeout": 10},
    )
    try:
        with engine.connect() as conn:
            verify_target_identity(
                conn,
                require_empty_schema=False,
                allowed_tables=EXPECTED_HEAD_UPGRADED_TABLES,
            )
            versions = [
                r[0]
                for r in conn.execute(text("SELECT version_num FROM alembic_version")).all()
            ]
            _assert(
                versions == [EXPECTED_HEAD_REVISION],
                f"Expected alembic_version [{EXPECTED_HEAD_REVISION!r}], got {versions!r}.",
            )
        _verify_all_app_tables_empty(engine)
        print(
            f"OK: Verified disposable PG17 target at head {EXPECTED_HEAD_REVISION} "
            f"(all {len(EXPECTED_HEAD_APP_TABLES)} tables empty)."
        )

        for name, scenario_fn in SCENARIOS:
            _truncate_app_tables(engine)
            scenario_fn(engine)
            print(f"OK: [{name}] passed.")

        _truncate_app_tables(engine)
        _verify_all_app_tables_empty(engine)
        print(
            f"ALL {len(SCENARIOS)} POSTGRESQL 17 QUOTA CONCURRENCY SCENARIOS PASSED."
        )
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
