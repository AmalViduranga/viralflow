"""Reusable isolated PostgreSQL 17 worker integration & stability verifier (VF-042A / VF-042B / VF-046).

Safety boundaries:
- Refuses to run unless ``VF_DISPOSABLE_PG17_URL`` is explicitly provided.
- Enforces strict full-name validation (``^viralflow_(ci|tmp)_pg17_[a-z0-9_]+$``),
  loopback-only host (``127.0.0.1`` / ``localhost`` / ``::1``), and rejects any
  connection-redirect query parameters (``host``, ``hostaddr``, ``service``, etc.).
- Verifies actual connected database name, schema (``public``), PostgreSQL major
  version (``17``), and positive database ownership marker
  (``COMMENT ON DATABASE ... IS 'viralflow-disposable-pg17-test-db'``) using
  explicit runtime exceptions (never ``assert``) BEFORE authorizing any
  destructive ``TRUNCATE`` or temporary role creation.
- Creates a unique per-run restricted role (never ``IF NOT EXISTS``, never
  touching pre-existing roles) and drops ONLY the role created by this run.
"""

from __future__ import annotations

from datetime import UTC, datetime
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
import time
from typing import Any
import uuid

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.jobs import (
    CancelJobCommand,
    ClaimJobCommand,
    EnqueueJobCommand,
    JobLifecycleService,
    JobQueueRepository,
    JobTypeRegistry,
    JobTypeSpec,
    QueueActorContext,
    QueuePolicyConfig,
)
from app.models.job import Job, JobStatus
from app.models.job_attempt import JobAttempt, JobAttemptStatus
from app.models.worker_heartbeat import WorkerHeartbeat, WorkerStatus
from tests.fake_handlers import (
    EchoInput,
    EchoOutput,
    PicklableCooperativeCancelHandler,
    PicklableEchoHandler,
    PicklableEnvProbeHandler,
    PicklableHangingHandler,
    PicklableLargeOutputHandler,
    ample_disk,
    seed_owner_and_channel,
)
from worker.config import WorkerAppEnvironment, WorkerRunMode, WorkerSettings
from worker.context import ExecutionContext
from worker.database import WorkerDatabaseManager
from worker.executor import JobExecutor
from worker.registry import JobHandlerRegistry
from worker.runner import EXIT_OK, WorkerRunner
from worker.workspace import AttemptWorkspaceManager

DISPOSABLE_DB_NAME_REGEX = re.compile(r"^viralflow_(ci|tmp)_pg17_[a-z0-9_]{1,40}$")
DISPOSABLE_DB_OWNERSHIP_MARKER = "viralflow-disposable-pg17-test-db"
FORBIDDEN_REDIRECT_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "host",
        "hostaddr",
        "service",
        "pgservice",
        "target_session_attrs",
        "passfile",
        "options",
        "dbname",
    }
)
_SAFE_ROLE_REGEX = re.compile(r"^vf_tmp_worker_[0-9a-f]{12}$")
_SAFE_ROLE_PASSWORD_REGEX = re.compile(r"^[0-9a-f]{48}$")


def _validate_disposable_url(raw_url: str) -> str:
    """Strictly validate that the target URL points ONLY to a disposable local PG17 DB."""
    if not raw_url or not raw_url.strip():
        raise RuntimeError("Disposable PostgreSQL URL must not be empty.")
    parsed = make_url(raw_url)
    driver = (parsed.drivername or "").strip().lower()
    if driver not in {"postgresql", "postgresql+psycopg"}:
        raise RuntimeError(f"Unsupported PostgreSQL driver {driver!r} for disposable verifier.")

    host = (parsed.host or "").strip().lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise RuntimeError(
            f"Refusing to run destructive verification against non-loopback host {host!r}."
        )

    db_name = (parsed.database or "").strip()
    if not DISPOSABLE_DB_NAME_REGEX.fullmatch(db_name):
        raise RuntimeError(
            f"Refusing to run destructive verification against non-disposable DB {db_name!r}. "
            "Database name must match '^viralflow_(ci|tmp)_pg17_[a-z0-9_]+$'."
        )

    for raw_key, raw_val in parsed.query.items():
        key = raw_key.strip().lower()
        if isinstance(raw_val, tuple):
            raise RuntimeError(f"Duplicate query parameter {raw_key!r} is forbidden.")
        if key in FORBIDDEN_REDIRECT_QUERY_KEYS:
            raise RuntimeError(
                f"Connection-redirecting query parameter {raw_key!r} is forbidden."
            )

    return raw_url


def verify_disposable_target(
    engine: Engine,
    *,
    expected_database: str,
    expected_marker: str = DISPOSABLE_DB_OWNERSHIP_MARKER,
) -> None:
    """Verify live database identity, PG17 major version, schema, and positive ownership marker.

    Never uses Python ``assert`` (which ``python -O`` strips); always raises
    ``RuntimeError`` before any destructive operation is authorized.
    """
    with engine.connect() as conn:
        actual_db = str(conn.execute(text("SELECT current_database()")).scalar_one() or "")
        if actual_db != expected_database:
            raise RuntimeError(
                f"Connected database {actual_db!r} does not match expected {expected_database!r}."
            )
        actual_schema = str(conn.execute(text("SELECT current_schema()")).scalar_one() or "")
        if actual_schema != "public":
            raise RuntimeError(
                f"Connected schema {actual_schema!r} does not match expected 'public'."
            )
        version_num_raw = conn.execute(text("SHOW server_version_num")).scalar_one()
        try:
            version_num = int(str(version_num_raw).strip())
        except ValueError as exc:
            raise RuntimeError(
                f"Unable to parse PostgreSQL server_version_num {version_num_raw!r}."
            ) from exc
        if not (170000 <= version_num < 180000):
            raise RuntimeError(
                f"Expected PostgreSQL 17 (170000..179999), got server_version_num={version_num}."
            )
        marker_raw = conn.execute(
            text(
                "SELECT pg_catalog.shobj_description(oid, 'pg_database') "
                "FROM pg_catalog.pg_database "
                "WHERE datname = current_database()"
            )
        ).scalar_one_or_none()
        actual_marker = str(marker_raw).strip() if marker_raw is not None else ""
        if actual_marker != expected_marker:
            raise RuntimeError(
                "Refusing destructive operations: target database is missing the required "
                f"disposable ownership marker {expected_marker!r} "
                f"(found {actual_marker!r}). Provision via COMMENT ON DATABASE first."
            )


def _generate_unique_restricted_role() -> tuple[str, str]:
    role_name = f"vf_tmp_worker_{uuid.uuid4().hex[:12]}"
    role_pw = secrets.token_hex(24)
    if not _SAFE_ROLE_REGEX.fullmatch(role_name):
        raise RuntimeError("Generated temporary role name failed strict validation.")
    if not _SAFE_ROLE_PASSWORD_REGEX.fullmatch(role_pw):
        raise RuntimeError("Generated temporary role password failed strict validation.")
    return role_name, role_pw


def _type_reg() -> JobTypeRegistry:
    specs = (
        JobTypeSpec("test_echo"),
        JobTypeSpec("test_hang"),
        JobTypeSpec("test_coop_cancel"),
        JobTypeSpec("test_env_probe"),
        JobTypeSpec("test_large_output"),
        JobTypeSpec("test_pg_probe"),
    )
    return JobTypeRegistry({s.job_type: s for s in specs})


def _truncate_all(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE TABLE api_usage, content_ideas, trend_observations, trends, "
                "trend_sources, job_attempts, worker_heartbeats, jobs, audit_logs, "
                "channel_schedule_slots, channel_settings, social_accounts, channels, "
                "auth_rate_limits, auth_recovery_codes, auth_totp_credentials, "
                "auth_challenges, auth_sessions, users RESTART IDENTITY CASCADE"
            )
        )


def _settings(url: str, ws_dir: Path, name: str = "vf-pg17") -> WorkerSettings:
    return WorkerSettings(
        _env_file=None,
        app_env=WorkerAppEnvironment.DEVELOPMENT,
        database_url=url,
        worker_name=name,
        worker_temp_dir=ws_dir,
        worker_db_pool_size=2,
        worker_db_max_overflow=0,
        worker_lease_seconds=30,
        worker_heartbeat_interval_seconds=5,
        worker_lease_safety_margin_seconds=5,
        worker_idle_exit_seconds=1,
    )


def run_all_scenarios(pg_url: str, iteration: int) -> None:
    validated_url = _validate_disposable_url(pg_url)
    parsed = make_url(validated_url)
    expected_db = parsed.database or ""

    admin_engine = create_engine(validated_url, pool_size=4, max_overflow=2)
    admin_factory: Any = sessionmaker(
        bind=admin_engine, class_=Session, autoflush=False, expire_on_commit=False
    )
    policy = QueuePolicyConfig(
        default_lease_seconds=30, app_env="development", enable_mock_jobs=False
    )
    treg = _type_reg()
    repo = JobQueueRepository(policy=policy, registry=treg)
    svc = JobLifecycleService(policy=policy, registry=treg)
    cleanup_authorized = False
    created_role_name: str | None = None

    try:
        verify_disposable_target(admin_engine, expected_database=expected_db)
        cleanup_authorized = True

        with tempfile.TemporaryDirectory(prefix=f"vf042a-pg17-r{iteration}-") as tmp:
            root = Path(tmp)

            # 1. Atomic claim + isolated subprocess execution + fenced completion + offline heartbeat.
            _truncate_all(admin_engine)
            with admin_factory() as db:
                user, ch = seed_owner_and_channel(db, now=datetime.now(UTC))
                enq = repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        QueueActorContext(owner_id=user.id),
                        ch.id,
                        "test_echo",
                        f"pg-ok-{iteration}",
                        input_payload={"value": f"pg-iter-{iteration}", "steps": 2},
                    ),
                )
                db.commit()

            cfg1 = _settings(validated_url, root / "s1", "vf-pg-s1")
            dbm1 = WorkerDatabaseManager(cfg1)
            reg1 = JobHandlerRegistry(app_env=cfg1.app_env)
            reg1.register(PicklableEchoHandler())
            r1 = WorkerRunner(
                settings=cfg1,
                registry=reg1,
                db_manager=dbm1,
                workspace_manager=AttemptWorkspaceManager(
                    cfg1.worker_temp_dir, disk_usage_fn=ample_disk
                ),
                repository=repo,
                lifecycle_service=svc,
                run_mode=WorkerRunMode.ONCE,
                install_signals=False,
                execution_mode="subprocess",
            )
            assert r1.run() == EXIT_OK
            assert dbm1.is_closed is True
            with admin_factory() as db:
                row = db.get(Job, enq.job.id)
                assert row is not None and row.status == JobStatus.COMPLETED.value
                assert row.result_payload == {
                    "echoed": f"pg-iter-{iteration}",
                    "temp_dir_exists": True,
                }
                hb = db.get(WorkerHeartbeat, r1.worker_id)
                assert (
                    hb is not None
                    and hb.status == WorkerStatus.OFFLINE.value
                    and hb.current_job_id is None
                )
            print(f"  [iter {iteration}] PASS 01: atomic_claim_subprocess_completion_offline", flush=True)

            # 2. Competing workers racing on one job -> exactly 1 winner, 0 duplicates.
            _truncate_all(admin_engine)
            with admin_factory() as db:
                user, ch = seed_owner_and_channel(db, now=datetime.now(UTC))
                enq2 = repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        QueueActorContext(owner_id=user.id),
                        ch.id,
                        "test_echo",
                        f"pg-race-{iteration}",
                    ),
                )
                db.commit()

            barrier = threading.Barrier(2)
            winners: list[str] = []
            wlock = threading.Lock()

            def _compete(idx: int) -> None:
                c = _settings(validated_url, root / f"s2-{idx}", f"vf-race-{idx}")
                dm = WorkerDatabaseManager(c)
                rg = JobHandlerRegistry(app_env=c.app_env)
                rg.register(PicklableEchoHandler())
                ex = JobExecutor(
                    settings=c,
                    db_manager=dm,
                    registry=rg,
                    workspace_manager=AttemptWorkspaceManager(
                        c.worker_temp_dir, disk_usage_fn=ample_disk
                    ),
                    worker_id=f"vf-race-w{idx}-{iteration}",
                    repository=repo,
                    lifecycle_service=svc,
                    execution_mode="subprocess",
                )
                try:
                    barrier.wait(timeout=10.0)
                    claimed = ex.claim_next_job(supported_job_types=("test_echo",))
                    if claimed is not None:
                        res = ex.execute_claimed_job(claimed)
                        assert res.outcome == "completed"
                        with wlock:
                            winners.append(ex.worker_id)
                finally:
                    dm.close()

            threads = [threading.Thread(target=_compete, args=(i,)) for i in (1, 2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30.0)
            assert len(winners) == 1
            with admin_factory() as db:
                row2 = db.get(Job, enq2.job.id)
                assert row2 is not None and row2.status == JobStatus.COMPLETED.value and row2.attempt_count == 1
            print(f"  [iter {iteration}] PASS 02: competing_workers_single_winner", flush=True)

            # 3. Live lease renewal, progress persistence, zero idle-in-tx, & connection budget (<= 2).
            _truncate_all(admin_engine)
            with admin_factory() as db:
                user, ch = seed_owner_and_channel(db, now=datetime.now(UTC))
                enq3 = repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        QueueActorContext(owner_id=user.id),
                        ch.id,
                        "test_pg_probe",
                        f"pg-hb-{iteration}",
                    ),
                )
                db.commit()

            idle_in_tx_observed: list[int] = []
            prog_seen = threading.Event()

            class _LivePgProbeHandler:
                job_type = "test_pg_probe"
                input_model = EchoInput
                output_model = EchoOutput
                is_simulated = False

                def execute(self, payload: EchoInput, context: ExecutionContext) -> EchoOutput:
                    # Verify ZERO execution-spanning idle-in-transaction sessions on PostgreSQL.
                    observed_zero = False
                    for _ in range(10):
                        with admin_engine.connect() as conn:
                            long_idle_tx = int(
                                conn.execute(
                                    text(
                                        "SELECT count(*) FROM pg_stat_activity "
                                        "WHERE datname = current_database() "
                                        "AND pid <> pg_backend_pid() "
                                        "AND state = 'idle in transaction' "
                                        "AND (clock_timestamp() - xact_start) > interval '250 milliseconds'"
                                    )
                                ).scalar_one()
                            )
                            any_idle_tx = int(
                                conn.execute(
                                    text(
                                        "SELECT count(*) FROM pg_stat_activity "
                                        "WHERE datname = current_database() "
                                        "AND pid <> pg_backend_pid() "
                                        "AND state = 'idle in transaction'"
                                    )
                                ).scalar_one()
                            )
                        assert long_idle_tx == 0, f"Detected execution-spanning transaction: {long_idle_tx}"
                        if any_idle_tx == 0:
                            observed_zero = True
                            break
                        time.sleep(0.05)
                    idle_in_tx_observed.append(0 if observed_zero else 1)
                    context.report_progress(45, "halfway-live-pg")
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        with admin_factory() as db_chk:
                            j_chk = db_chk.get(Job, enq3.job.id)
                            if j_chk is not None and j_chk.progress_percent == 45:
                                prog_seen.set()
                                break
                        time.sleep(0.1)
                    return EchoOutput(echoed="probe-ok")

            cfg3 = _settings(validated_url, root / "s3", "vf-pg-probe")
            dbm3 = WorkerDatabaseManager(cfg3)
            reg3 = JobHandlerRegistry(app_env=cfg3.app_env)
            reg3.register(_LivePgProbeHandler())
            ex3 = JobExecutor(
                settings=cfg3,
                db_manager=dbm3,
                registry=reg3,
                workspace_manager=AttemptWorkspaceManager(
                    cfg3.worker_temp_dir, disk_usage_fn=ample_disk
                ),
                worker_id=f"vf-probe-{iteration}",
                repository=repo,
                lifecycle_service=svc,
                execution_mode="in_process",
                heartbeat_interval_seconds=0.5,
                progress_coalesce_seconds=0.1,
                supervision_poll_seconds=0.05,
            )
            max_pool_size = 0
            try:
                c3 = ex3.claim_next_job(supported_job_types=("test_pg_probe",))
                assert c3 is not None
                r3 = ex3.execute_claimed_job(c3)
                assert r3.outcome == "completed"
                pool: Any = dbm3.get_engine().pool
                max_pool_size = int(pool.size())
            finally:
                dbm3.close()
            assert idle_in_tx_observed == [0]
            assert prog_seen.is_set()
            assert max_pool_size <= 2
            print(f"  [iter {iteration}] PASS 03: live_lease_renewal_progress_zero_idle_tx_budget_le_2", flush=True)

            # 4. Live cooperative cancellation in isolated subprocess.
            _truncate_all(admin_engine)
            with admin_factory() as db:
                user, ch = seed_owner_and_channel(db, now=datetime.now(UTC))
                enq4 = repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        QueueActorContext(owner_id=user.id),
                        ch.id,
                        "test_coop_cancel",
                        f"pg-cancel-{iteration}",
                    ),
                )
                db.commit()
            cfg4 = _settings(validated_url, root / "s4", "vf-pg-cancel")
            dbm4 = WorkerDatabaseManager(cfg4)
            reg4 = JobHandlerRegistry(app_env=cfg4.app_env)
            reg4.register(PicklableCooperativeCancelHandler())
            ex4 = JobExecutor(
                settings=cfg4,
                db_manager=dbm4,
                registry=reg4,
                workspace_manager=AttemptWorkspaceManager(
                    cfg4.worker_temp_dir, disk_usage_fn=ample_disk
                ),
                worker_id=f"vf-cancel-{iteration}",
                repository=repo,
                lifecycle_service=svc,
                execution_mode="subprocess",
                heartbeat_interval_seconds=0.4,
                supervision_poll_seconds=0.05,
            )
            try:
                c4 = ex4.claim_next_job(supported_job_types=("test_coop_cancel",))
                assert c4 is not None

                def _cancel_live() -> None:
                    flag = cfg4.worker_temp_dir / str(enq4.job.id) / "1" / "coop.flag"
                    until = time.monotonic() + 15.0
                    while not flag.exists() and time.monotonic() < until:
                        time.sleep(0.05)
                    assert flag.exists()
                    for _ in range(5):
                        with admin_factory() as db_c:
                            cur_row = db_c.get(Job, enq4.job.id)
                            assert cur_row is not None
                            try:
                                svc.cancel_job(
                                    db_c,
                                    CancelJobCommand(
                                        QueueActorContext(owner_id=user.id),
                                        enq4.job.id,
                                        expected_version=cur_row.version,
                                        reason="live-stop",
                                    ),
                                )
                                db_c.commit()
                                return
                            except Exception as exc:
                                db_c.rollback()
                                if type(exc).__name__ != "JobVersionConflictError":
                                    raise
                    raise AssertionError("Failed to cancel job after version retries")

                tc = threading.Thread(target=_cancel_live, daemon=True)
                tc.start()
                r4 = ex4.execute_claimed_job(c4)
                tc.join(timeout=20.0)
                assert r4.outcome == "cancelled" and r4.final_job_status == JobStatus.CANCELLED.value
            finally:
                dbm4.close()
            print(f"  [iter {iteration}] PASS 04: live_cooperative_cancellation_subprocess", flush=True)

            # 5. Stale crash recovery + late stale-worker completion rejection.
            _truncate_all(admin_engine)
            with admin_factory() as db:
                user, ch = seed_owner_and_channel(db, now=datetime.now(UTC))
                enq5 = repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        QueueActorContext(owner_id=user.id),
                        ch.id,
                        "test_echo",
                        f"pg-recover-{iteration}",
                        max_attempts=3,
                    ),
                )
                c_dead = repo.claim_next_job(
                    db, ClaimJobCommand("vf-crashed", "vf-crashed", ("test_echo",), lease_seconds=15)
                )
                assert c_dead is not None
                db.execute(
                    text("UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '5 seconds' WHERE id = :jid"),
                    {"jid": enq5.job.id},
                )
                db.commit()

            with admin_factory() as db:
                rec = svc.recover_stale_leases(db, limit=20)
                assert rec.recovered_count == 1
                db.execute(
                    text("UPDATE jobs SET scheduled_for = clock_timestamp() - interval '1 second' WHERE id = :jid"),
                    {"jid": enq5.job.id},
                )
                db.commit()

            cfg5a = _settings(validated_url, root / "s5a", "vf-stale-a")
            dbm5a = WorkerDatabaseManager(cfg5a)
            reg5 = JobHandlerRegistry(app_env=cfg5a.app_env)
            reg5.register(PicklableEchoHandler())
            ex5a = JobExecutor(
                settings=cfg5a,
                db_manager=dbm5a,
                registry=reg5,
                workspace_manager=AttemptWorkspaceManager(
                    cfg5a.worker_temp_dir, disk_usage_fn=ample_disk
                ),
                worker_id="vf-crashed",
                repository=repo,
                lifecycle_service=svc,
                execution_mode="subprocess",
            )
            try:
                stale_res = ex5a.execute_claimed_job(c_dead)
                assert stale_res.outcome == "lease_lost"
            finally:
                dbm5a.close()

            cfg5b = _settings(validated_url, root / "s5b", "vf-live-b")
            dbm5b = WorkerDatabaseManager(cfg5b)
            r5b = WorkerRunner(
                settings=cfg5b,
                registry=reg5,
                db_manager=dbm5b,
                workspace_manager=AttemptWorkspaceManager(
                    cfg5b.worker_temp_dir, disk_usage_fn=ample_disk
                ),
                repository=repo,
                lifecycle_service=svc,
                run_mode=WorkerRunMode.ONCE,
                install_signals=False,
                execution_mode="subprocess",
            )
            assert r5b.run() == EXIT_OK
            with admin_factory() as db:
                row5 = db.get(Job, enq5.job.id)
                assert row5 is not None and row5.status == JobStatus.COMPLETED.value and row5.attempt_count == 2
            print(f"  [iter {iteration}] PASS 05: stale_recovery_and_late_completion_rejection", flush=True)

            # 6. Live hard timeout with active heartbeat supervisor kills hanging subprocess.
            _truncate_all(admin_engine)
            with admin_factory() as db:
                user, ch = seed_owner_and_channel(db, now=datetime.now(UTC))
                enq6 = repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        QueueActorContext(owner_id=user.id),
                        ch.id,
                        "test_hang",
                        f"pg-timeout-{iteration}",
                        timeout_seconds=5,
                        max_attempts=2,
                    ),
                )
                db.commit()
            cfg6 = _settings(validated_url, root / "s6", "vf-pg-timeout")
            dbm6 = WorkerDatabaseManager(cfg6)
            reg6 = JobHandlerRegistry(app_env=cfg6.app_env)
            reg6.register(PicklableHangingHandler())
            ex6 = JobExecutor(
                settings=cfg6,
                db_manager=dbm6,
                registry=reg6,
                workspace_manager=AttemptWorkspaceManager(
                    cfg6.worker_temp_dir, disk_usage_fn=ample_disk
                ),
                worker_id=f"vf-timeout-{iteration}",
                repository=repo,
                lifecycle_service=svc,
                execution_mode="subprocess",
                heartbeat_interval_seconds=1.0,
                supervision_poll_seconds=0.05,
                terminate_grace_seconds=0.25,
            )
            try:
                c6 = ex6.claim_next_job(supported_job_types=("test_hang",))
                assert c6 is not None
                r6 = ex6.execute_claimed_job(c6)
                assert r6.process_terminated is True
                assert r6.outcome in ("timed_out", "lease_lost")
                assert not (cfg6.worker_temp_dir / str(enq6.job.id)).exists()
                if r6.outcome == "lease_lost":
                    with admin_factory() as db:
                        rec6 = svc.recover_stale_leases(db, limit=20)
                        db.commit()
                        assert rec6.recovered_count == 1
                with admin_factory() as db:
                    att6 = db.get(JobAttempt, c6.attempt_id)
                    assert att6 is not None and att6.status in (
                        JobAttemptStatus.TIMED_OUT.value,
                        JobAttemptStatus.LEASE_EXPIRED.value,
                    )
            finally:
                dbm6.close()
            print(f"  [iter {iteration}] PASS 06: live_hard_timeout_kills_hanging_subprocess", flush=True)

            # 7. Restricted least-privilege worker role + idle-exit offline cleanup.
            _truncate_all(admin_engine)
            with admin_factory() as db:
                user, ch = seed_owner_and_channel(db, now=datetime.now(UTC))
                enq7 = repo.enqueue_job(
                    db,
                    EnqueueJobCommand(
                        QueueActorContext(owner_id=user.id),
                        ch.id,
                        "test_echo",
                        f"pg-role-{iteration}",
                    ),
                )
                db.commit()

            role_name, role_pw = _generate_unique_restricted_role()
            restricted_url = parsed.set(
                username=role_name, password=role_pw
            ).render_as_string(hide_password=False)

            with admin_engine.begin() as conn:
                # Strict CREATE ROLE (never IF NOT EXISTS): refuses to touch any pre-existing role.
                conn.execute(
                    text(
                        f"CREATE ROLE {role_name} LOGIN PASSWORD '{role_pw}' "
                        "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT"
                    )
                )
                created_role_name = role_name
                conn.execute(text(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role_name}"))
                conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {role_name}"))
                conn.execute(text(f"GRANT SELECT (id, owner_id, status, version) ON channels TO {role_name}"))
                conn.execute(text(f"GRANT SELECT ON channel_settings TO {role_name}"))
                conn.execute(text(f"GRANT SELECT, INSERT, UPDATE ON jobs, job_attempts, worker_heartbeats TO {role_name}"))
                conn.execute(text(f"GRANT INSERT ON audit_logs TO {role_name}"))

            cfg7 = _settings(restricted_url, root / "s7", "vf-restricted")
            dbm7 = WorkerDatabaseManager(cfg7)
            reg7 = JobHandlerRegistry(app_env=cfg7.app_env)
            reg7.register(PicklableEchoHandler())
            r7 = WorkerRunner(
                settings=cfg7,
                registry=reg7,
                db_manager=dbm7,
                workspace_manager=AttemptWorkspaceManager(
                    cfg7.worker_temp_dir, disk_usage_fn=ample_disk
                ),
                repository=repo,
                lifecycle_service=svc,
                run_mode=WorkerRunMode.IDLE_EXIT,
                idle_exit_seconds=1,
                install_signals=False,
                execution_mode="subprocess",
            )
            assert r7.run() == EXIT_OK
            assert r7.last_stats is not None
            assert r7.last_stats.jobs_completed == 1
            assert r7.last_stats.shutdown_reason == "idle_exit"
            assert dbm7.is_closed is True
            with admin_factory() as db:
                row7 = db.get(Job, enq7.job.id)
                assert row7 is not None and row7.status == JobStatus.COMPLETED.value
                hb7 = db.get(WorkerHeartbeat, r7.worker_id)
                assert hb7 is not None and hb7.status == WorkerStatus.OFFLINE.value
            print(f"  [iter {iteration}] PASS 07: restricted_worker_role_and_idle_exit_offline", flush=True)

            # 8. Live PG17 subprocess env isolation + 24 KiB pipe-safe IPC + 1 MiB rejection.
            _truncate_all(admin_engine)
            os.environ["VF_TEST_SYNTHETIC_SECRET"] = "SyntheticPg17ParentMarker_999"
            try:
                with admin_factory() as db:
                    user, ch = seed_owner_and_channel(db, now=datetime.now(UTC))
                    enq8a = repo.enqueue_job(
                        db,
                        EnqueueJobCommand(
                            QueueActorContext(owner_id=user.id),
                            ch.id,
                            "test_env_probe",
                            f"pg-env-iso-{iteration}",
                        ),
                    )
                    enq8b = repo.enqueue_job(
                        db,
                        EnqueueJobCommand(
                            QueueActorContext(owner_id=user.id),
                            ch.id,
                            "test_large_output",
                            f"pg-ipc-24k-{iteration}",
                            input_payload={"value": "24000", "steps": 100},
                        ),
                    )
                    enq8c = repo.enqueue_job(
                        db,
                        EnqueueJobCommand(
                            QueueActorContext(owner_id=user.id),
                            ch.id,
                            "test_large_output",
                            f"pg-ipc-1m-{iteration}",
                            input_payload={"value": str(1024 * 1024), "steps": 5},
                        ),
                    )
                    db.commit()

                cfg8 = _settings(validated_url, root / "s8", "vf-pg-iso")
                dbm8 = WorkerDatabaseManager(cfg8)
                reg8 = JobHandlerRegistry(app_env=cfg8.app_env)
                reg8.register(PicklableEnvProbeHandler())
                reg8.register(PicklableLargeOutputHandler())
                ex8 = JobExecutor(
                    settings=cfg8,
                    db_manager=dbm8,
                    registry=reg8,
                    workspace_manager=AttemptWorkspaceManager(
                        cfg8.worker_temp_dir, disk_usage_fn=ample_disk
                    ),
                    worker_id=f"vf-iso-{iteration}",
                    repository=repo,
                    lifecycle_service=svc,
                    execution_mode="subprocess",
                )
                try:
                    c8a = ex8.claim_next_job(supported_job_types=("test_env_probe",))
                    assert c8a is not None
                    assert ex8.execute_claimed_job(c8a).outcome == "completed"

                    c8b = ex8.claim_next_job(supported_job_types=("test_large_output",))
                    assert c8b is not None
                    assert ex8.execute_claimed_job(c8b).outcome == "completed"

                    c8c = ex8.claim_next_job(supported_job_types=("test_large_output",))
                    assert c8c is not None
                    r8c = ex8.execute_claimed_job(c8c)
                    assert r8c.outcome == "failed" and r8c.error_code == "invalid_job_output"
                finally:
                    dbm8.close()

                with admin_factory() as db:
                    r8a = db.get(Job, enq8a.job.id)
                    assert r8a is not None and r8a.result_payload == {
                        "saw_database_url": False,
                        "saw_synthetic_secret": False,
                        "saw_auth_secret": False,
                        "saw_oauth_secret": False,
                        "cwd_matches_temp_dir": True,
                    }
                    r8b = db.get(Job, enq8b.job.id)
                    assert r8b is not None and r8b.result_payload is not None
                    assert len(r8b.result_payload["blob"]) == 24_000
                    r8c_row = db.get(Job, enq8c.job.id)
                    assert r8c_row is not None and r8c_row.status == JobStatus.FAILED.value
            finally:
                os.environ.pop("VF_TEST_SYNTHETIC_SECRET", None)
            print(f"  [iter {iteration}] PASS 08: live_subprocess_env_isolation_and_bounded_ipc", flush=True)

        if cleanup_authorized:
            _truncate_all(admin_engine)
    finally:
        cleanup_error: Exception | None = None
        if cleanup_authorized:
            try:
                _truncate_all(admin_engine)
            except Exception as exc:
                cleanup_error = exc
            if created_role_name is not None and _SAFE_ROLE_REGEX.fullmatch(created_role_name):
                try:
                    with admin_engine.begin() as conn:
                        conn.execute(
                            text(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {created_role_name}")
                        )
                        conn.execute(text(f"REVOKE ALL ON SCHEMA public FROM {created_role_name}"))
                        conn.execute(text(f"DROP ROLE {created_role_name}"))
                except Exception as exc:
                    if cleanup_error is None:
                        cleanup_error = exc
        admin_engine.dispose()
        if cleanup_error is not None and sys.exc_info()[0] is None:
            raise cleanup_error


def main() -> int:
    raw_url = os.environ.get("VF_DISPOSABLE_PG17_URL", "").strip()
    if not raw_url:
        print(
            "ERROR: VF_DISPOSABLE_PG17_URL must be set to a disposable localhost PG17 DB.",
            file=sys.stderr,
        )
        return 2
    iterations = int(os.environ.get("VF_PG17_ITERATIONS", "3"))
    for idx in range(1, iterations + 1):
        print(f"=== VF-042A LIVE PG17 STABILITY RUN {idx}/{iterations} ===", flush=True)
        run_all_scenarios(raw_url, idx)
    print(f"ALL {iterations}x8 = {iterations * 8} LIVE PG17 WORKER STABILITY EXECUTIONS PASSED!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
