"""Disposable PostgreSQL 17 integration and concurrency verifier for GitHub Actions CI.

Safety & isolation guarantees:
- Reuses ``verify_ci_migrations.build_ci_database_url()`` and
  ``verify_target_identity()`` so execution FAILS CLOSED unless
  ``GITHUB_ACTIONS=true``, ``VIRALFLOW_ALLOW_CI_MIGRATION_TEST=1``, no inherited
  ``DATABASE_URL`` is present, and the target is strictly the loopback
  PostgreSQL 17 disposable database ``viralflow_ci_test`` migrated to head.
- Lives outside ``backend/tests/`` so the local offline ``pytest`` suite never
  requires PostgreSQL or Docker and never touches live databases.
- Uses independent pooled PostgreSQL connections, deterministic synchronization
  (``threading.Barrier``, ``threading.Event``, and ``pg_stat_activity`` lock
  waiter inspection), bounded timeouts, and explicit assertions—never flaky
  blind sleeps.
- Leaves all registered application tables cleanly truncated on exit while
  preserving ``alembic_version`` at head.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import sys
import threading
import time
import uuid

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import Engine, create_engine, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.auth.authorization import get_owned_channel, scoped_channels_query
from app.auth.exceptions import (
    ChannelNotFoundError,
    InvalidChallengeError,
    InvalidCredentialsError,
    InvalidMfaCodeError,
    RateLimitedError,
    SessionRevokedError,
)
from app.auth.login_service import (
    authenticate_password_and_create_challenge,
    change_administrator_password,
)
from app.auth.mfa_crypto import TotpSecretEncryptor
from app.auth.mfa_service import MfaService
from app.auth.passwords import (
    Argon2ResourceGuard,
    PasswordHasherConfig,
    PasswordHashingService,
)
from app.auth.rate_limit import RateLimitService
from app.auth.sessions import (
    MfaCompletionMethod,
    MfaVerificationProof,
    SessionConfig,
    SessionService,
)
from app.auth.totp import generate_totp_code, totp_time_step
from app.channels.exceptions import (
    ChannelArchivedError,
    ChannelSlugConflictError,
    ChannelVersionConflictError,
    DestinationPlatformConflictError,
)
from app.channels.schemas import (
    ChannelLifecycleActionRequest,
    ContentPreferencesInput,
    CreateChannelDestinationRequest,
    CreateChannelRequest,
    DisconnectChannelDestinationRequest,
    ReplaceChannelScheduleRequest,
    ScheduleSlotInput,
    UpdateChannelDestinationRequest,
    UpdateChannelRequest,
    UpdateChannelSettingsRequest,
)
from app.channels.service import (
    create_channel,
    create_channel_destination,
    disconnect_channel_destination,
    replace_channel_schedule,
    transition_channel_lifecycle,
    update_channel,
    update_channel_destination,
    update_channel_settings,
)
from app.models.audit_log import AuditLog
from app.models.auth_challenge import AuthChallenge, AuthChallengePurpose
from app.models.auth_rate_limit import AuthRateLimit, AuthRateLimitScope
from app.models.auth_recovery_code import AuthRecoveryCode
from app.models.auth_session import AuthSession, AuthSessionRevokeReason
from app.models.auth_totp_credential import AuthTotpCredential, TotpCredentialStatus
from app.models.channel import Channel, ChannelStatus
from app.models.channel_settings import AutomationMode, ChannelSettings
from app.models.social_account import SocialAccount, SocialAccountStatus
from app.models.user import User
from scripts.verify_ci_migrations import (
    EXPECTED_HEAD_APP_TABLES,
    EXPECTED_HEAD_REVISION,
    EXPECTED_HEAD_UPGRADED_TABLES,
    SafetyGuardError,
    VerificationError,
    build_ci_database_url,
    verify_target_identity,
)

# Synthetic CI-only test credentials (never real secrets).
_CI_ADMIN_EMAIL = "ci-admin@example.invalid"
_CI_PASSWORD_OLD = "Synthetic-CI-Admin-Passphrase-Old-1!"
_CI_PASSWORD_NEW = "Synthetic-CI-Admin-Passphrase-New-2!"
_CI_PEPPER = b"synthetic-ci-vf015-pepper-with-plenty-of-entropy-bytes!"
_CI_TOTP_KEY_V1 = b"\x5a" * 32
_BARRIER_TIMEOUT_SECONDS = 10.0
_THREAD_TIMEOUT_SECONDS = 15.0

_CI_HASHER = PasswordHashingService(
    config=PasswordHasherConfig(memory_cost_kib=19456, time_cost=2, parallelism=1),
    resource_guard=Argon2ResourceGuard(max_concurrency=2, max_total_memory_kib=65536),
)
_CI_PASSWORD_OLD_HASH = _CI_HASHER.hash_password(_CI_PASSWORD_OLD)

_TRUNCATE_TABLES_SQL = "TRUNCATE TABLE " + ", ".join(reversed(EXPECTED_HEAD_APP_TABLES))


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise VerificationError(message)


def _truncate_app_tables(engine: Engine) -> None:
    """Reset all registered head application tables while preserving alembic_version."""
    with engine.begin() as conn:
        conn.execute(text(_TRUNCATE_TABLES_SQL))


def _verify_all_app_tables_empty(engine: Engine) -> None:
    with engine.connect() as conn:
        for table_name in EXPECTED_HEAD_APP_TABLES:
            count = conn.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar_one()
            _assert(
                int(count) == 0,
                f"Expected 0 rows in '{table_name}', found {count}.",
            )


def _wait_for_pg_lock_waiter(
    engine: Engine,
    *,
    query_substring: str,
    timeout_seconds: float = 5.0,
) -> None:
    """Wait deterministically until PostgreSQL reports a backend waiting on a Lock."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        with engine.connect() as obs:
            waiter_count = obs.execute(
                text(
                    "SELECT COUNT(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() "
                    "AND pid <> pg_backend_pid() "
                    "AND wait_event_type = 'Lock' "
                    "AND query ILIKE :pattern"
                ),
                {"pattern": f"%{query_substring}%"},
            ).scalar_one()
            if int(waiter_count) >= 1:
                return
        time.sleep(0.02)
    raise VerificationError(
        f"Timed out waiting for PostgreSQL row-lock waiter matching {query_substring!r}."
    )


def _make_mfa_service() -> MfaService:
    encryptor = TotpSecretEncryptor(
        keys={"v1": _CI_TOTP_KEY_V1},
        active_key_version="v1",
    )
    return MfaService(
        encryptor=encryptor,
        recovery_pepper=_CI_PEPPER,
        issuer="ViralFlow-CI",
    )


def _make_rate_limit_service() -> RateLimitService:
    return RateLimitService(pepper=_CI_PEPPER)


def _seed_admin(
    factory: sessionmaker[Session],
    *,
    now: datetime,
    email: str = _CI_ADMIN_EMAIL,
    password_hash: str = _CI_PASSWORD_OLD_HASH,
) -> uuid.UUID:
    with factory() as db:
        admin = User(
            id=uuid.uuid4(),
            email=email,
            password_hash=password_hash,
            is_active=True,
            created_at=now - timedelta(days=1),
            updated_at=now - timedelta(days=1),
        )
        db.add(admin)
        db.commit()
        return admin.id


def _seed_admin_with_active_mfa(
    factory: sessionmaker[Session],
    *,
    now: datetime,
) -> tuple[uuid.UUID, str, tuple[str, ...], uuid.UUID, str]:
    """Seed admin, enroll+confirm TOTP, return (user_id, totp_secret, recovery_codes, session_id, raw_session_token)."""
    user_id = _seed_admin(factory, now=now)
    mfa = _make_mfa_service()
    sessions = SessionService(SessionConfig())

    with factory() as db:
        challenge_res = authenticate_password_and_create_challenge(
            db,
            email=_CI_ADMIN_EMAIL,
            password=_CI_PASSWORD_OLD,
            password_hasher=_CI_HASHER,
            challenge_ttl_seconds=300,
            user_agent="Mozilla/5.0 (Windows NT 10.0) Chrome/130.0",
            client_ip="198.51.100.10",
            now=now,
        )
        _assert(
            challenge_res.status == "mfa_enrollment_required",
            f"Expected mfa_enrollment_required, got {challenge_res.status!r}.",
        )
        prov = mfa.start_enrollment(
            db,
            raw_challenge_token=challenge_res.raw_challenge_token,
            now=now,
        )
        code = generate_totp_code(prov.manual_entry_key, step=totp_time_step(now))
        confirm = mfa.confirm_enrollment(
            db,
            raw_challenge_token=challenge_res.raw_challenge_token,
            totp_code=code,
            session_service=sessions,
            client_ip="198.51.100.10",
            now=now,
        )
        db.commit()
        return (
            user_id,
            prov.manual_entry_key,
            confirm.recovery_codes,
            confirm.created_session.session.id,
            confirm.created_session.raw_session_token,
        )


def _create_mfa_verify_challenge(
    factory: sessionmaker[Session],
    *,
    now: datetime,
) -> tuple[uuid.UUID, str]:
    with factory() as db:
        res = authenticate_password_and_create_challenge(
            db,
            email=_CI_ADMIN_EMAIL,
            password=_CI_PASSWORD_OLD,
            password_hasher=_CI_HASHER,
            challenge_ttl_seconds=300,
            user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0) Safari/604.1",
            client_ip="203.0.113.25",
            now=now,
        )
        _assert(
            res.status == "mfa_required",
            f"Expected mfa_required, got {res.status!r}.",
        )
        db.commit()
        return res.challenge_id, res.raw_challenge_token


def _expect_pg_integrity_error(
    conn,
    sql: str,
    params: dict[str, object],
    *,
    expected_sqlstate: str,
    expected_constraint: str,
    case_name: str,
) -> None:
    savepoint = conn.begin_nested()
    try:
        conn.execute(text(sql), params)
    except IntegrityError as exc:
        orig = exc.orig
        sqlstate = getattr(orig, "sqlstate", None)
        diag = getattr(orig, "diag", None)
        constraint_name = getattr(diag, "constraint_name", None) if diag else None
        savepoint.rollback()
        _assert(
            sqlstate == expected_sqlstate,
            f"[{case_name}] expected SQLSTATE {expected_sqlstate}, got {sqlstate!r}.",
        )
        _assert(
            constraint_name == expected_constraint,
            f"[{case_name}] expected constraint {expected_constraint!r}, got {constraint_name!r}.",
        )
        return
    savepoint.rollback()
    raise VerificationError(
        f"[{case_name}] expected IntegrityError ({expected_sqlstate}/{expected_constraint}), "
        "but statement succeeded."
    )


# ---------------------------------------------------------------------------
# Scenario 1: Alembic schema & revision consistency on PostgreSQL 17
# ---------------------------------------------------------------------------


def scenario_schema_and_migration_consistency(
    engine: Engine,
    _factory: sessionmaker[Session],
) -> None:
    with engine.connect() as conn:
        verify_target_identity(
            conn,
            require_empty_schema=False,
            allowed_tables=EXPECTED_HEAD_UPGRADED_TABLES,
        )
        versions = [
            r[0] for r in conn.execute(text("SELECT version_num FROM alembic_version")).all()
        ]
        _assert(
            versions == [EXPECTED_HEAD_REVISION],
            f"Expected alembic_version [{EXPECTED_HEAD_REVISION!r}], got {versions!r}.",
        )


# ---------------------------------------------------------------------------
# Scenario 2: Concurrent session validation, revocation, rotation & capacity cap
# ---------------------------------------------------------------------------


def scenario_concurrent_session_validation_revocation_and_rotation(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    touch_now = now + timedelta(seconds=120)
    user_id = _seed_admin(factory, now=now)
    sessions = SessionService(SessionConfig())

    # 2a) Guarded activity UPDATE blocked on concurrent revocation must re-read & fail closed.
    with factory() as db:
        created = sessions.create_session_after_mfa(
            db,
            user_id=user_id,
            mfa_proof=MfaVerificationProof(
                method=MfaCompletionMethod.MFA_TOTP,
                challenge_id=uuid.uuid4(),
            ),
            device_label="Desktop Chrome",
            now=now,
        )
        db.commit()

    lock_acquired = threading.Event()
    release_revoke = threading.Event()

    def _revoke_holder() -> None:
        with factory() as db:
            # Lock the session row explicitly so validate_session's guarded UPDATE blocks.
            db.execute(
                select(AuthSession.id)
                .where(AuthSession.id == created.session.id)
                .with_for_update()
            ).one()
            lock_acquired.set()
            _assert(
                release_revoke.wait(timeout=_BARRIER_TIMEOUT_SECONDS),
                "Timed out waiting to release revoke transaction.",
            )
            sessions.revoke_session(
                db,
                user_id=user_id,
                session_id=created.session.id,
                reason=AuthSessionRevokeReason.REMOTE_REVOKE,
                now=touch_now,
            )
            db.commit()

    def _validate_racer() -> str:
        _assert(
            lock_acquired.wait(timeout=_BARRIER_TIMEOUT_SECONDS),
            "Timed out waiting for revoke holder to acquire lock.",
        )
        with factory() as db:
            try:
                sessions.validate_session(
                    db,
                    raw_token=created.raw_session_token,
                    allow_idle_extension=True,
                    now=touch_now,
                )
                db.commit()
                return "unexpected_success"
            except SessionRevokedError:
                db.rollback()
                return "revoked"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_revoke = pool.submit(_revoke_holder)
        f_validate = pool.submit(_validate_racer)
        _wait_for_pg_lock_waiter(engine, query_substring="UPDATE auth_sessions")
        release_revoke.set()
        f_revoke.result(timeout=_THREAD_TIMEOUT_SECONDS)
        outcome = f_validate.result(timeout=_THREAD_TIMEOUT_SECONDS)

    _assert(
        outcome == "revoked",
        f"Expected validate_session racing revoke to raise SessionRevokedError, got {outcome!r}.",
    )

    # Confirm revoked session was NOT resurrected.
    with factory() as db:
        row = db.execute(
            select(AuthSession).where(AuthSession.id == created.session.id)
        ).scalar_one()
        _assert(row.revoked_at is not None, "Revoked session must stay revoked.")
        _assert(
            row.last_activity_at == now,
            "Blocked validate_session must not overwrite revoked session activity.",
        )

    # 2b) 4 concurrent validate_session calls: all succeed, exactly 1 extends activity.
    with factory() as db:
        s2 = sessions.create_session_after_mfa(
            db,
            user_id=user_id,
            mfa_proof=MfaVerificationProof(
                method=MfaCompletionMethod.MFA_TOTP,
                challenge_id=uuid.uuid4(),
            ),
            device_label="Mobile Safari",
            now=now,
        )
        db.commit()

    barrier4 = threading.Barrier(4, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _concurrent_validate() -> bool:
        with factory() as db:
            barrier4.wait()
            validated = sessions.validate_session(
                db,
                raw_token=s2.raw_session_token,
                allow_idle_extension=True,
                now=touch_now,
            )
            db.commit()
            return validated.activity_extended

    with ThreadPoolExecutor(max_workers=4) as pool:
        extended_flags = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in [pool.submit(_concurrent_validate) for _ in range(4)]
        ]
    _assert(
        extended_flags.count(True) == 1 and extended_flags.count(False) == 3,
        f"Expected exactly 1 activity extension out of 4 concurrent reads, got {extended_flags!r}.",
    )

    # 2c) 2 concurrent rotate_session calls on same session -> exactly 1 succeeds, 1 SessionRevokedError.
    barrier2 = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _concurrent_rotate() -> str:
        with factory() as db:
            barrier2.wait()
            try:
                sessions.rotate_session(
                    db,
                    user_id=user_id,
                    current_session_id=s2.session.id,
                    now=touch_now + timedelta(seconds=10),
                )
                db.commit()
                return "rotated"
            except SessionRevokedError:
                db.rollback()
                return "revoked"

    with ThreadPoolExecutor(max_workers=2) as pool:
        rot_results = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in [pool.submit(_concurrent_rotate) for _ in range(2)]
        ]
    _assert(
        sorted(rot_results) == ["revoked", "rotated"],
        f"Expected exactly one rotation winner and one SessionRevokedError, got {rot_results!r}.",
    )

    with factory() as db:
        active_after_rot = sessions.list_active_sessions(
            db, user_id=user_id, now=touch_now + timedelta(seconds=10)
        )
        _assert(
            len(active_after_rot) == 1,
            f"Expected exactly 1 active session after concurrent rotation, found {len(active_after_rot)}.",
        )

    # 2d) Concurrent session creation under max_active_sessions=10 enforces strict cap <= 10.
    base_cap_now = touch_now + timedelta(seconds=20)
    with factory() as db:
        for i in range(8):  # Already 1 active -> total 9 active before race.
            sessions.create_session_after_mfa(
                db,
                user_id=user_id,
                mfa_proof=MfaVerificationProof(
                    method=MfaCompletionMethod.MFA_TOTP,
                    challenge_id=uuid.uuid4(),
                ),
                device_label=f"Device {i}",
                now=base_cap_now + timedelta(seconds=i),
            )
        db.commit()

    cap_barrier = threading.Barrier(4, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _concurrent_create(idx: int) -> uuid.UUID:
        with factory() as db:
            cap_barrier.wait()
            res = sessions.create_session_after_mfa(
                db,
                user_id=user_id,
                mfa_proof=MfaVerificationProof(
                    method=MfaCompletionMethod.MFA_TOTP,
                    challenge_id=uuid.uuid4(),
                ),
                device_label=f"RaceDevice {idx}",
                now=base_cap_now + timedelta(seconds=20),
            )
            db.commit()
            return res.session.id

    with ThreadPoolExecutor(max_workers=4) as pool:
        created_ids = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in [pool.submit(_concurrent_create, i) for i in range(4)]
        ]
    _assert(len(set(created_ids)) == 4, "All 4 concurrent session creations should succeed.")

    with factory() as db:
        active_final = sessions.list_active_sessions(
            db, user_id=user_id, now=base_cap_now + timedelta(seconds=30)
        )
        _assert(
            len(active_final) == 10,
            f"Expected exactly 10 active sessions under concurrency cap, got {len(active_final)}.",
        )
        evicted_count = db.execute(
            select(func.count(AuthSession.id)).where(
                AuthSession.user_id == user_id,
                AuthSession.revoke_reason
                == AuthSessionRevokeReason.SESSION_LIMIT_EXCEEDED.value,
            )
        ).scalar_one()
        _assert(
            int(evicted_count) == 3,
            f"Expected 3 oldest sessions evicted by cap (9 + 4 - 10), got {evicted_count}.",
        )


# ---------------------------------------------------------------------------
# Scenario 3: Password change racing with concurrent login
# ---------------------------------------------------------------------------


def scenario_password_change_racing_with_login(
    _engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 12, 20, 12, 30, 0, tzinfo=UTC)
    t_change = t0 + timedelta(seconds=60)  # Fresh TOTP step
    user_id, secret, _, current_session_id, _ = _seed_admin_with_active_mfa(
        factory, now=t0
    )
    mfa = _make_mfa_service()
    sessions = SessionService(SessionConfig())

    login_verified_old_pw = threading.Event()
    pw_change_committed = threading.Event()

    class _SyncLoginHasher(PasswordHashingService):
        def verify_password(self, password: str, password_hash: str) -> bool:
            ok = super().verify_password(password, password_hash)
            if ok:
                login_verified_old_pw.set()
                _assert(
                    pw_change_committed.wait(timeout=_BARRIER_TIMEOUT_SECONDS),
                    "Timed out waiting for password change commit.",
                )
            return ok

    sync_hasher = _SyncLoginHasher(
        config=PasswordHasherConfig(memory_cost_kib=19456, time_cost=2, parallelism=1),
        resource_guard=Argon2ResourceGuard(max_concurrency=2, max_total_memory_kib=65536),
    )

    def _raced_login() -> str:
        with factory() as db:
            try:
                authenticate_password_and_create_challenge(
                    db,
                    email=_CI_ADMIN_EMAIL,
                    password=_CI_PASSWORD_OLD,
                    password_hasher=sync_hasher,
                    challenge_ttl_seconds=300,
                    now=t_change,
                )
                db.commit()
                return "unexpected_challenge_issued"
            except InvalidCredentialsError:
                db.commit()  # Persist auth.login_failed audit cleanly.
                return "rejected"

    def _password_change() -> None:
        _assert(
            login_verified_old_pw.wait(timeout=_BARRIER_TIMEOUT_SECONDS),
            "Timed out waiting for login Argon2id check.",
        )
        fresh_code = generate_totp_code(secret, step=totp_time_step(t_change))
        with factory() as db:
            change_administrator_password(
                db,
                user_id=user_id,
                current_session_id=current_session_id,
                current_password=_CI_PASSWORD_OLD,
                new_password=_CI_PASSWORD_NEW,
                totp_code=fresh_code,
                password_hasher=_CI_HASHER,
                session_service=sessions,
                totp_verifier=mfa.as_reauth_totp_verifier(),
                now=t_change,
            )
            db.commit()
        pw_change_committed.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_login = pool.submit(_raced_login)
        f_change = pool.submit(_password_change)
        f_change.result(timeout=_THREAD_TIMEOUT_SECONDS)
        login_outcome = f_login.result(timeout=_THREAD_TIMEOUT_SECONDS)

    _assert(
        login_outcome == "rejected",
        f"Stale-password login racing password change must fail, got {login_outcome!r}.",
    )

    with factory() as db:
        open_challenges = db.execute(
            select(func.count(AuthChallenge.id)).where(
                AuthChallenge.user_id == user_id,
                AuthChallenge.consumed_at.is_(None),
                AuthChallenge.revoked_at.is_(None),
            )
        ).scalar_one()
        _assert(
            int(open_challenges) == 0,
            f"Expected 0 open MFA challenges after raced stale login, found {open_challenges}.",
        )
        updated_hash = db.execute(
            select(User.password_hash).where(User.id == user_id)
        ).scalar_one()
        _assert(
            _CI_HASHER.verify_password(_CI_PASSWORD_NEW, updated_hash),
            "Database must persist the newly changed password hash.",
        )


# ---------------------------------------------------------------------------
# Scenario 4: Concurrent MFA challenge consumption (exactly-once)
# ---------------------------------------------------------------------------


def scenario_concurrent_mfa_challenge_consumption(
    _engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 12, 20, 13, 0, 0, tzinfo=UTC)
    t_verify = t0 + timedelta(seconds=60)
    user_id, secret, _, _, _ = _seed_admin_with_active_mfa(factory, now=t0)
    challenge_id, raw_challenge_token = _create_mfa_verify_challenge(
        factory, now=t_verify
    )
    totp_code = generate_totp_code(secret, step=totp_time_step(t_verify))
    mfa = _make_mfa_service()
    sessions = SessionService(SessionConfig())

    barrier = threading.Barrier(3, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _attempt() -> str:
        with factory() as db:
            barrier.wait()
            try:
                mfa.verify_totp_challenge(
                    db,
                    raw_challenge_token=raw_challenge_token,
                    totp_code=totp_code,
                    session_service=sessions,
                    now=t_verify,
                )
                db.commit()
                return "success"
            except (InvalidChallengeError, InvalidMfaCodeError):
                db.rollback()
                return "rejected"

    with ThreadPoolExecutor(max_workers=3) as pool:
        outcomes = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in [pool.submit(_attempt) for _ in range(3)]
        ]
    _assert(
        outcomes.count("success") == 1 and outcomes.count("rejected") == 2,
        f"Expected exactly 1 winner and 2 rejections on concurrent challenge consume, got {outcomes!r}.",
    )

    with factory() as db:
        ch = db.execute(
            select(AuthChallenge).where(AuthChallenge.id == challenge_id)
        ).scalar_one()
        _assert(ch.consumed_at is not None, "Challenge must be marked consumed.")
        session_count = db.execute(
            select(func.count(AuthSession.id)).where(AuthSession.user_id == user_id)
        ).scalar_one()
        # 1 from enrollment + 1 from the single winning verify_totp_challenge.
        _assert(
            int(session_count) == 2,
            f"Expected exactly 2 total sessions (1 enroll + 1 verify), found {session_count}.",
        )


# ---------------------------------------------------------------------------
# Scenario 5: Concurrent TOTP replay & recovery-code double redemption
# ---------------------------------------------------------------------------


def scenario_concurrent_totp_replay_and_recovery_double_redemption(
    _engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 12, 20, 13, 30, 0, tzinfo=UTC)
    t_totp = t0 + timedelta(seconds=60)
    t_recovery = t0 + timedelta(seconds=120)
    user_id, secret, recovery_codes, _, _ = _seed_admin_with_active_mfa(factory, now=t0)
    mfa = _make_mfa_service()
    sessions = SessionService(SessionConfig())

    # 5a) 2 distinct challenges racing the SAME TOTP code -> exactly 1 succeeds, 1 InvalidMfaCodeError.
    _, ch_tok_1 = _create_mfa_verify_challenge(factory, now=t_totp)
    _, ch_tok_2 = _create_mfa_verify_challenge(factory, now=t_totp)
    shared_totp = generate_totp_code(secret, step=totp_time_step(t_totp))

    barrier_totp = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _totp_race(token: str) -> str:
        with factory() as db:
            barrier_totp.wait()
            try:
                mfa.verify_totp_challenge(
                    db,
                    raw_challenge_token=token,
                    totp_code=shared_totp,
                    session_service=sessions,
                    now=t_totp,
                )
                db.commit()
                return "success"
            except InvalidMfaCodeError:
                db.commit()  # Persist failed attempt counter & audit cleanly.
                return "replayed"

    with ThreadPoolExecutor(max_workers=2) as pool:
        totp_outcomes = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in [pool.submit(_totp_race, ch_tok_1), pool.submit(_totp_race, ch_tok_2)]
        ]
    _assert(
        sorted(totp_outcomes) == ["replayed", "success"],
        f"Expected exactly 1 TOTP winner and 1 replay rejection, got {totp_outcomes!r}.",
    )

    # 5b) 2 distinct challenges racing the SAME single-use recovery code -> exactly 1 succeeds.
    _, rec_tok_1 = _create_mfa_verify_challenge(factory, now=t_recovery)
    _, rec_tok_2 = _create_mfa_verify_challenge(factory, now=t_recovery)
    shared_recovery_code = recovery_codes[0]

    barrier_rec = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _recovery_race(token: str) -> str:
        with factory() as db:
            barrier_rec.wait()
            try:
                mfa.verify_recovery_code_challenge(
                    db,
                    raw_challenge_token=token,
                    recovery_code=shared_recovery_code,
                    session_service=sessions,
                    now=t_recovery,
                )
                db.commit()
                return "redeemed"
            except InvalidMfaCodeError:
                db.commit()
                return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        rec_outcomes = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in [
                pool.submit(_recovery_race, rec_tok_1),
                pool.submit(_recovery_race, rec_tok_2),
            ]
        ]
    _assert(
        sorted(rec_outcomes) == ["redeemed", "rejected"],
        f"Expected exactly 1 recovery redemption and 1 rejection, got {rec_outcomes!r}.",
    )

    with factory() as db:
        used_count = db.execute(
            select(func.count(AuthRecoveryCode.id)).where(
                AuthRecoveryCode.user_id == user_id,
                AuthRecoveryCode.used_at.is_not(None),
            )
        ).scalar_one()
        unused_count = db.execute(
            select(func.count(AuthRecoveryCode.id)).where(
                AuthRecoveryCode.user_id == user_id,
                AuthRecoveryCode.used_at.is_(None),
                AuthRecoveryCode.revoked_at.is_(None),
            )
        ).scalar_one()
        _assert(
            int(used_count) == 1 and int(unused_count) == 9,
            f"Expected 1 used and 9 unused recovery codes, got used={used_count}, unused={unused_count}.",
        )


# ---------------------------------------------------------------------------
# Scenario 6: Recovery-code regeneration racing with session revocation
# ---------------------------------------------------------------------------


def scenario_recovery_regeneration_vs_session_revocation(
    _engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 12, 20, 14, 0, 0, tzinfo=UTC)
    t_regen = t0 + timedelta(seconds=60)
    user_id, secret, _, session_id, _ = _seed_admin_with_active_mfa(factory, now=t0)
    mfa = _make_mfa_service()
    sessions = SessionService(SessionConfig())

    with factory() as db:
        initial_step = db.execute(
            select(AuthTotpCredential.last_used_step).where(
                AuthTotpCredential.user_id == user_id,
                AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
            )
        ).scalar_one()

    argon2_done = threading.Event()
    session_revoked = threading.Event()

    class _SyncRegenHasher(PasswordHashingService):
        def verify_password(self, password: str, password_hash: str) -> bool:
            ok = super().verify_password(password, password_hash)
            if ok:
                argon2_done.set()
                _assert(
                    session_revoked.wait(timeout=_BARRIER_TIMEOUT_SECONDS),
                    "Timed out waiting for concurrent session revocation.",
                )
            return ok

    sync_hasher = _SyncRegenHasher(
        config=PasswordHasherConfig(memory_cost_kib=19456, time_cost=2, parallelism=1),
        resource_guard=Argon2ResourceGuard(max_concurrency=2, max_total_memory_kib=65536),
    )

    def _regen_worker() -> str:
        fresh_code = generate_totp_code(secret, step=totp_time_step(t_regen))
        with factory() as db:
            try:
                mfa.regenerate_recovery_codes(
                    db,
                    user_id=user_id,
                    current_session_id=session_id,
                    current_password=_CI_PASSWORD_OLD,
                    totp_code=fresh_code,
                    password_hasher=sync_hasher,
                    now=t_regen,
                )
                db.commit()
                return "unexpected_regenerated"
            except SessionRevokedError:
                db.rollback()
                return "revoked"

    def _revoke_worker() -> None:
        _assert(
            argon2_done.wait(timeout=_BARRIER_TIMEOUT_SECONDS),
            "Timed out waiting for regen Argon2id verification.",
        )
        with factory() as db:
            sessions.revoke_session(
                db,
                user_id=user_id,
                session_id=session_id,
                reason=AuthSessionRevokeReason.REMOTE_REVOKE,
                now=t_regen,
            )
            db.commit()
        session_revoked.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_regen = pool.submit(_regen_worker)
        f_revoke = pool.submit(_revoke_worker)
        f_revoke.result(timeout=_THREAD_TIMEOUT_SECONDS)
        regen_outcome = f_regen.result(timeout=_THREAD_TIMEOUT_SECONDS)

    _assert(
        regen_outcome == "revoked",
        f"Expected recovery regeneration racing revocation to fail SessionRevokedError, got {regen_outcome!r}.",
    )

    with factory() as db:
        revoked_codes = db.execute(
            select(func.count(AuthRecoveryCode.id)).where(
                AuthRecoveryCode.user_id == user_id,
                AuthRecoveryCode.revoked_at.is_not(None),
            )
        ).scalar_one()
        total_codes = db.execute(
            select(func.count(AuthRecoveryCode.id)).where(
                AuthRecoveryCode.user_id == user_id,
            )
        ).scalar_one()
        step_after = db.execute(
            select(AuthTotpCredential.last_used_step).where(
                AuthTotpCredential.user_id == user_id,
                AuthTotpCredential.status == TotpCredentialStatus.ACTIVE.value,
            )
        ).scalar_one()
        _assert(
            int(revoked_codes) == 0 and int(total_codes) == 10,
            f"Recovery codes must be untouched on revoked regeneration (revoked={revoked_codes}, total={total_codes}).",
        )
        _assert(
            step_after == initial_step,
            f"TOTP last_used_step must not advance on revoked regeneration ({initial_step} -> {step_after}).",
        )


# ---------------------------------------------------------------------------
# Scenario 7: Concurrent failed login counter updates (atomic ON CONFLICT)
# ---------------------------------------------------------------------------


def scenario_concurrent_rate_limit_failure_increments(
    _engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 12, 20, 14, 30, 0, tzinfo=UTC)
    rl = _make_rate_limit_service()
    workers = 6
    barrier = threading.Barrier(workers, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _fail_once(offset_ms: int) -> int:
        with factory() as db:
            barrier.wait()
            status = rl.record_failure(
                db,
                scope=AuthRateLimitScope.LOGIN_ACCOUNT,
                subject=_CI_ADMIN_EMAIL,
                now=t0 + timedelta(milliseconds=offset_ms),
            )
            db.commit()
            return status.failure_count

    with ThreadPoolExecutor(max_workers=workers) as pool:
        counts = [
            f.result(timeout=_THREAD_TIMEOUT_SECONDS)
            for f in [pool.submit(_fail_once, i * 10) for i in range(workers)]
        ]
    _assert(
        len(counts) == workers and max(counts) == workers,
        f"Expected monotonic concurrent failure counts reaching {workers}, got {counts!r}.",
    )

    with factory() as db:
        row = db.execute(
            select(AuthRateLimit).where(
                AuthRateLimit.scope == AuthRateLimitScope.LOGIN_ACCOUNT.value
            )
        ).scalar_one()
        _assert(
            row.failure_count == workers,
            f"Lost update detected: expected failure_count={workers}, got {row.failure_count}.",
        )
        _assert(
            row.blocked_until is not None and row.blocked_until >= row.last_attempt_at,
            "6th failure must enforce an active cooldown >= last_attempt_at.",
        )


# ---------------------------------------------------------------------------
# Scenario 8: Rate-limit cooldown schedule & 15-minute window boundary
# ---------------------------------------------------------------------------


def scenario_rate_limit_cooldowns_and_window_boundaries(
    _engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    t = datetime(2026, 12, 20, 15, 0, 0, tzinfo=UTC)
    rl = _make_rate_limit_service()
    subject = "198.51.100.77"

    with factory() as db:
        # 5 free failures: no cooldown.
        for i in range(1, 6):
            st = rl.record_failure(
                db, scope=AuthRateLimitScope.LOGIN_IP, subject=subject, now=t
            )
            _assert(
                st.failure_count == i and st.blocked_until is None,
                f"Failure {i} should remain unblocked.",
            )
            rl.check_allowed(
                db, scope=AuthRateLimitScope.LOGIN_IP, subject=subject, now=t
            )
        db.commit()

        # Failures 6..9 follow 30s -> 60s -> 300s -> 900s cap within the 15-minute window.
        for expected_count, expected_cooldown in (
            (6, 30),
            (7, 60),
            (8, 300),
            (9, 900),
        ):
            st = rl.record_failure(
                db, scope=AuthRateLimitScope.LOGIN_IP, subject=subject, now=t
            )
            db.commit()
            _assert(
                st.failure_count == expected_count
                and st.retry_after_seconds == expected_cooldown,
                f"Failure {expected_count}: expected {expected_cooldown}s cooldown, got {st!r}.",
            )
            # 1 second before expiry -> blocked with Retry-After == 1.
            blocked_hit = False
            try:
                rl.check_allowed(
                    db,
                    scope=AuthRateLimitScope.LOGIN_IP,
                    subject=subject,
                    now=t + timedelta(seconds=expected_cooldown - 1),
                )
            except RateLimitedError as exc:
                blocked_hit = exc.retry_after_seconds == 1
            _assert(blocked_hit, f"Expected RateLimitedError(1s) at failure {expected_count}.")
            db.commit()

            if expected_count < 9:
                # Exact boundary -> allowed again (no permanent lockout).
                t = t + timedelta(seconds=expected_cooldown)
                rl.check_allowed(
                    db, scope=AuthRateLimitScope.LOGIN_IP, subject=subject, now=t
                )

        # Failure 10 inside the same 15-minute window stays capped at 900s (never > 900s).
        t_cap = t + timedelta(seconds=1)
        st_10 = rl.record_failure(
            db, scope=AuthRateLimitScope.LOGIN_IP, subject=subject, now=t_cap
        )
        db.commit()
        _assert(
            st_10.failure_count == 10 and st_10.retry_after_seconds == 900,
            f"Failure 10 should remain capped at 900s cooldown, got {st_10!r}.",
        )

        # Exact cooldown expiry boundary -> allowed again (automatic recovery, no permanent lockout).
        t_recovered = t_cap + timedelta(seconds=900)
        rl.check_allowed(
            db, scope=AuthRateLimitScope.LOGIN_IP, subject=subject, now=t_recovered
        )

        # Window expiration boundary: >= 900s past window_started_at AND cooldown expired resets to 1.
        st_reset = rl.record_failure(
            db, scope=AuthRateLimitScope.LOGIN_IP, subject=subject, now=t_recovered
        )
        db.commit()
        _assert(
            st_reset.failure_count == 1 and st_reset.blocked_until is None,
            f"Expected expired window to reset failure_count to 1, got {st_reset!r}.",
        )


# ---------------------------------------------------------------------------
# Scenario 9: Successful auth reset_bucket racing with concurrent failures
# ---------------------------------------------------------------------------


def scenario_rate_limit_reset_racing_with_failures(
    _engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    t0 = datetime(2026, 12, 20, 16, 0, 0, tzinfo=UTC)
    rl = _make_rate_limit_service()
    subject = "race-account@example.invalid"

    with factory() as db:
        for _ in range(5):
            rl.record_failure(
                db, scope=AuthRateLimitScope.LOGIN_ACCOUNT, subject=subject, now=t0
            )
        db.commit()

    # Run 3 synchronized rounds with intentionally skewed timestamps (t0+1s..t0+6s)
    # proving PostgreSQL CHECK constraints never fail under lock-wait skew.
    for round_idx in range(3):
        base = t0 + timedelta(seconds=round_idx * 10)
        barrier = threading.Barrier(6, timeout=_BARRIER_TIMEOUT_SECONDS)

        def _worker(kind: str, offset_sec: int) -> None:
            ts = base + timedelta(seconds=offset_sec)
            with factory() as db:
                barrier.wait()
                if kind == "reset":
                    rl.reset_bucket(
                        db,
                        scope=AuthRateLimitScope.LOGIN_ACCOUNT,
                        subject=subject,
                        now=ts,
                    )
                else:
                    rl.record_failure(
                        db,
                        scope=AuthRateLimitScope.LOGIN_ACCOUNT,
                        subject=subject,
                        now=ts,
                    )
                db.commit()

        tasks = [
            ("fail", 1),
            ("fail", 2),
            ("reset", 3),
            ("fail", 4),
            ("fail", 5),
            ("reset", 6),
        ]
        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_worker, kind, sec) for kind, sec in tasks]
            for fut in futs:
                fut.result(timeout=_THREAD_TIMEOUT_SECONDS)

    with factory() as db:
        row = db.execute(
            select(AuthRateLimit).where(
                AuthRateLimit.scope == AuthRateLimitScope.LOGIN_ACCOUNT.value
            )
        ).scalar_one()
        _assert(
            row.failure_count >= 0
            and row.last_attempt_at >= row.window_started_at
            and (row.blocked_until is None or row.blocked_until >= row.last_attempt_at),
            f"Rate-limit row invariants violated after concurrent reset/failure race: {row!r}.",
        )


# ---------------------------------------------------------------------------
# Scenario 10: Cleanup racing with active/re-activated rate-limit buckets
# ---------------------------------------------------------------------------


def scenario_rate_limit_cleanup_racing_with_active_bucket(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    now = datetime(2026, 12, 20, 17, 0, 0, tzinfo=UTC)
    stale_time = now - timedelta(hours=30)
    rl = _make_rate_limit_service()

    stale_key = rl.bucket_key(scope=AuthRateLimitScope.LOGIN_IP, subject="198.51.100.1")
    raced_key = rl.bucket_key(scope=AuthRateLimitScope.LOGIN_IP, subject="198.51.100.2")
    blocked_key = rl.bucket_key(scope=AuthRateLimitScope.LOGIN_IP, subject="198.51.100.3")

    with factory() as db:
        db.add_all(
            [
                AuthRateLimit(
                    id=uuid.uuid4(),
                    scope=AuthRateLimitScope.LOGIN_IP.value,
                    bucket_key=stale_key,
                    failure_count=2,
                    window_started_at=stale_time,
                    blocked_until=None,
                    last_attempt_at=stale_time,
                    created_at=stale_time,
                    updated_at=stale_time,
                ),
                AuthRateLimit(
                    id=uuid.uuid4(),
                    scope=AuthRateLimitScope.LOGIN_IP.value,
                    bucket_key=raced_key,
                    failure_count=2,
                    window_started_at=stale_time,
                    blocked_until=None,
                    last_attempt_at=stale_time,
                    created_at=stale_time,
                    updated_at=stale_time,
                ),
                AuthRateLimit(
                    id=uuid.uuid4(),
                    scope=AuthRateLimitScope.LOGIN_IP.value,
                    bucket_key=blocked_key,
                    failure_count=8,
                    window_started_at=stale_time,
                    blocked_until=now + timedelta(minutes=5),
                    last_attempt_at=stale_time,
                    created_at=stale_time,
                    updated_at=stale_time,
                ),
            ]
        )
        db.commit()

    update_locked = threading.Event()
    release_update = threading.Event()

    def _activate_raced_bucket() -> None:
        with factory() as db:
            # Updates raced_bucket to last_attempt_at=now and holds PostgreSQL row lock until commit.
            rl.record_failure(
                db,
                scope=AuthRateLimitScope.LOGIN_IP,
                subject="198.51.100.2",
                now=now,
            )
            update_locked.set()
            _assert(
                release_update.wait(timeout=_BARRIER_TIMEOUT_SECONDS),
                "Timed out waiting to commit raced bucket update.",
            )
            db.commit()

    def _run_cleanup() -> int:
        _assert(
            update_locked.wait(timeout=_BARRIER_TIMEOUT_SECONDS),
            "Timed out waiting for raced bucket row lock.",
        )
        with factory() as db:
            res = rl.purge_expired_rate_limits(
                db,
                retention_hours=24,
                batch_size=100,
                now=now,
            )
            db.commit()
            return res.deleted_count

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_upd = pool.submit(_activate_raced_bucket)
        f_purge = pool.submit(_run_cleanup)
        _wait_for_pg_lock_waiter(engine, query_substring="DELETE FROM auth_rate_limits")
        release_update.set()
        f_upd.result(timeout=_THREAD_TIMEOUT_SECONDS)
        deleted_count = f_purge.result(timeout=_THREAD_TIMEOUT_SECONDS)

    _assert(
        deleted_count == 1,
        f"Cleanup must delete ONLY the truly stale bucket (1), deleted {deleted_count}.",
    )

    with factory() as db:
        remaining_keys = set(
            db.execute(select(AuthRateLimit.bucket_key)).scalars().all()
        )
        _assert(
            remaining_keys == {raced_key, blocked_key},
            f"Expected raced & blocked buckets to survive cleanup, found {remaining_keys!r}.",
        )


# ---------------------------------------------------------------------------
# Scenario 11: Channel ownership isolation on PostgreSQL 17
# ---------------------------------------------------------------------------


def scenario_channel_ownership_isolation(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    now = datetime(2026, 12, 20, 18, 0, 0, tzinfo=UTC)
    owner_id = _seed_admin(factory, now=now)
    foreign_owner_id = uuid.uuid4()

    with factory() as db:
        ch = Channel(
            id=uuid.uuid4(),
            owner_id=owner_id,
            slug="twistloop-ci",
            display_name="TwistLoop CI",
            status=ChannelStatus.DRAFT.value,
        )
        db.add(ch)
        db.commit()

        owned = get_owned_channel(db, channel_id=ch.id, owner_id=owner_id)
        _assert(owned.id == ch.id and owned.owner_id == owner_id, "Owner must access own channel.")

        owned_list = db.execute(scoped_channels_query(owner_id=owner_id)).scalars().all()
        foreign_list = db.execute(
            scoped_channels_query(owner_id=foreign_owner_id)
        ).scalars().all()
        _assert(
            len(owned_list) == 1 and len(foreign_list) == 0,
            "Scoped query must return only owner-matched channels.",
        )

        cross_owner_rejected = False
        try:
            get_owned_channel(db, channel_id=ch.id, owner_id=foreign_owner_id)
        except ChannelNotFoundError:
            cross_owner_rejected = True
        _assert(cross_owner_rejected, "Foreign owner must receive ChannelNotFoundError.")

        missing_rejected = False
        try:
            get_owned_channel(db, channel_id=uuid.uuid4(), owner_id=owner_id)
        except ChannelNotFoundError:
            missing_rejected = True
        _assert(missing_rejected, "Nonexistent channel_id must receive ChannelNotFoundError.")

    # Verify PostgreSQL FK prevents creating a channel for a nonexistent owner_id.
    with engine.begin() as conn:
        _expect_pg_integrity_error(
            conn,
            "INSERT INTO channels (owner_id, slug, display_name) "
            "VALUES (:owner_id, 'orphan-ci', 'Orphan CI')",
            {"owner_id": foreign_owner_id},
            expected_sqlstate="23503",
            expected_constraint="fk_channels_owner_id_users",
            case_name="channel with unknown owner_id rejected by FK",
        )


# ---------------------------------------------------------------------------
# Scenario 12: Transaction rollback atomicity & PostgreSQL auth constraints
# ---------------------------------------------------------------------------


def scenario_transaction_rollback_and_db_constraints(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    now = datetime(2026, 12, 20, 19, 0, 0, tzinfo=UTC)
    user_id = _seed_admin(factory, now=now)
    mfa = _make_mfa_service()
    sessions = SessionService(SessionConfig())

    # 12a) Roll back an entire multi-table MFA confirmation transaction; verify zero partial writes.
    with factory() as db:
        ch = authenticate_password_and_create_challenge(
            db,
            email=_CI_ADMIN_EMAIL,
            password=_CI_PASSWORD_OLD,
            password_hasher=_CI_HASHER,
            challenge_ttl_seconds=300,
            now=now,
        )
        prov = mfa.start_enrollment(
            db, raw_challenge_token=ch.raw_challenge_token, now=now
        )
        db.commit()

    with factory() as db:
        code = generate_totp_code(prov.manual_entry_key, step=totp_time_step(now))
        mfa.confirm_enrollment(
            db,
            raw_challenge_token=ch.raw_challenge_token,
            totp_code=code,
            session_service=sessions,
            now=now,
        )
        # Simulate crash / downstream failure before commit!
        db.rollback()

    with factory() as db:
        persisted_ch = db.execute(
            select(AuthChallenge).where(AuthChallenge.id == ch.challenge_id)
        ).scalar_one()
        persisted_totp = db.execute(
            select(AuthTotpCredential).where(AuthTotpCredential.id == prov.credential_id)
        ).scalar_one()
        session_cnt = db.execute(select(func.count(AuthSession.id))).scalar_one()
        rec_cnt = db.execute(select(func.count(AuthRecoveryCode.id))).scalar_one()
        enrolled_audits = db.execute(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == "auth.mfa_enrolled"
            )
        ).scalar_one()
        _assert(persisted_ch.consumed_at is None, "Rolled-back challenge must stay unconsumed.")
        _assert(
            persisted_totp.status == TotpCredentialStatus.PENDING.value,
            "Rolled-back TOTP credential must stay pending.",
        )
        _assert(
            int(session_cnt) == 0 and int(rec_cnt) == 0 and int(enrolled_audits) == 0,
            "Rolled-back enrollment must leave 0 sessions, 0 recovery codes, 0 enrolled audits.",
        )

    # 12b) Live PostgreSQL 17 database constraint checks via rolled-back savepoints.
    with engine.begin() as conn:
        _expect_pg_integrity_error(
            conn,
            "INSERT INTO users (email, password_hash) VALUES ('second@example.invalid', 'h')",
            {},
            expected_sqlstate="23505",
            expected_constraint="ux_users_single_admin",
            case_name="single-admin index rejects second user",
        )
        _expect_pg_integrity_error(
            conn,
            "INSERT INTO auth_sessions "
            "(user_id, token_digest, csrf_token, device_label, created_at, "
            "last_activity_at, idle_expires_at, absolute_expires_at, revoked_at, revoke_reason) "
            "VALUES (:u, :d, 'csrf', 'dev', :now, :now, :idle, :abs, :now, NULL)",
            {
                "u": user_id,
                "d": "a" * 64,
                "now": now,
                "idle": now + timedelta(minutes=30),
                "abs": now + timedelta(hours=24),
            },
            expected_sqlstate="23514",
            expected_constraint="ck_auth_sessions_revoked_requires_reason",
            case_name="revoked session without reason rejected",
        )
        _expect_pg_integrity_error(
            conn,
            "INSERT INTO auth_challenges "
            "(user_id, token_digest, purpose, device_label, expires_at, consumed_at, revoked_at, created_at) "
            "VALUES (:u, :d, 'mfa_verify', 'dev', :exp, :now, :now, :now)",
            {
                "u": user_id,
                "d": "b" * 64,
                "now": now,
                "exp": now + timedelta(minutes=5),
            },
            expected_sqlstate="23514",
            expected_constraint="ck_auth_challenges_consumed_and_revoked_mutually_exclusive",
            case_name="challenge both consumed and revoked rejected",
        )
        _expect_pg_integrity_error(
            conn,
            "INSERT INTO auth_rate_limits "
            "(scope, bucket_key, failure_count, window_started_at, last_attempt_at) "
            "VALUES ('login_account', :k, 1, :ws, :la)",
            {
                "k": "c" * 64,
                "ws": now,
                "la": now - timedelta(seconds=10),
            },
            expected_sqlstate="23514",
            expected_constraint="ck_auth_rate_limits_last_attempt_gte_window_start",
            case_name="rate limit last_attempt_at < window_started_at rejected",
        )
        _expect_pg_integrity_error(
            conn,
            "INSERT INTO auth_rate_limits "
            "(scope, bucket_key, failure_count, window_started_at, last_attempt_at, blocked_until) "
            "VALUES ('login_account', :k, 6, :ws, :la, :bu)",
            {
                "k": "d" * 64,
                "ws": now - timedelta(seconds=60),
                "la": now,
                "bu": now - timedelta(seconds=5),
            },
            expected_sqlstate="23514",
            expected_constraint="ck_auth_rate_limits_blocked_until_gte_last_attempt",
            case_name="rate limit blocked_until < last_attempt_at rejected",
        )


def scenario_concurrent_channel_slug_and_version_conflicts(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    """Verify exactly-once concurrent slug creation and row-locked version conflicts on PG 17."""
    now = datetime(2026, 12, 21, 16, 0, 0, tzinfo=UTC)
    owner_id = _seed_admin(factory, now=now)

    # 1. Two independent connections race to create the same normalized slug.
    barrier_create = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _race_create(slug_variant: str) -> str:
        with factory() as db:
            barrier_create.wait()
            try:
                ch = create_channel(
                    db,
                    owner_id=owner_id,
                    payload=CreateChannelRequest(
                        display_name="TwistLoop Race",
                        slug=slug_variant,
                    ),
                    now=now,
                )
                db.commit()
                return f"created:{ch.id}"
            except ChannelSlugConflictError:
                db.rollback()
                return "slug_conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_race_create, "twistloop-race")
        f2 = pool.submit(_race_create, "TwistLoop-Race")
        outcomes_create = [
            f1.result(timeout=_THREAD_TIMEOUT_SECONDS),
            f2.result(timeout=_THREAD_TIMEOUT_SECONDS),
        ]

    created_outcomes = [o for o in outcomes_create if o.startswith("created:")]
    conflict_outcomes = [o for o in outcomes_create if o == "slug_conflict"]
    _assert(
        len(created_outcomes) == 1 and len(conflict_outcomes) == 1,
        f"Expected exactly 1 created and 1 slug_conflict, got {outcomes_create!r}.",
    )
    created_channel_id = uuid.UUID(created_outcomes[0].split(":", 1)[1])

    # 2. Two independent connections race update + activate with identical version=1.
    barrier_ver = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _race_update() -> str:
        with factory() as db:
            barrier_ver.wait()
            try:
                update_channel(
                    db,
                    owner_id=owner_id,
                    channel_id=created_channel_id,
                    payload=UpdateChannelRequest(
                        version=1,
                        display_name="TwistLoop Updated",
                    ),
                    now=now + timedelta(seconds=10),
                )
                db.commit()
                return "updated"
            except ChannelVersionConflictError:
                db.rollback()
                return "version_conflict"

    def _race_activate() -> str:
        with factory() as db:
            barrier_ver.wait()
            try:
                transition_channel_lifecycle(
                    db,
                    owner_id=owner_id,
                    channel_id=created_channel_id,
                    action="activate",
                    payload=ChannelLifecycleActionRequest(version=1),
                    now=now + timedelta(seconds=10),
                )
                db.commit()
                return "activated"
            except ChannelVersionConflictError:
                db.rollback()
                return "version_conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        fu = pool.submit(_race_update)
        fa = pool.submit(_race_activate)
        outcomes_ver = [
            fu.result(timeout=_THREAD_TIMEOUT_SECONDS),
            fa.result(timeout=_THREAD_TIMEOUT_SECONDS),
        ]

    _assert(
        outcomes_ver.count("version_conflict") == 1
        and len([o for o in outcomes_ver if o in {"updated", "activated"}]) == 1,
        f"Expected exactly 1 winner and 1 version_conflict, got {outcomes_ver!r}.",
    )

    with factory() as check_db:
        ch_after = check_db.get(Channel, created_channel_id)
        _assert(
            ch_after is not None and ch_after.version == 2,
            "Winner must advance version to 2.",
        )


def scenario_concurrent_channel_settings_and_archive_races(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    """Verify PG 17 settings version conflicts, archive-vs-settings lock ordering, and draft->archive->reactivate->resume."""
    now = datetime(2026, 12, 21, 17, 0, 0, tzinfo=UTC)
    owner_id = _seed_admin(factory, now=now)

    # 1. Verify Draft -> Archive -> Reactivate -> Resume satisfies ck_channels_active_requires_activated_at on PG 17.
    with factory() as db:
        draft_ch = create_channel(
            db,
            owner_id=owner_id,
            payload=CreateChannelRequest(
                display_name="Draft Resume Guard",
                slug="draft-resume-guard",
            ),
            now=now,
        )
        draft_id = draft_ch.id
        transition_channel_lifecycle(
            db,
            owner_id=owner_id,
            channel_id=draft_id,
            action="archive",
            payload=ChannelLifecycleActionRequest(version=1),
            now=now + timedelta(seconds=10),
        )
        transition_channel_lifecycle(
            db,
            owner_id=owner_id,
            channel_id=draft_id,
            action="reactivate",
            payload=ChannelLifecycleActionRequest(version=2),
            now=now + timedelta(seconds=20),
        )
        resumed = transition_channel_lifecycle(
            db,
            owner_id=owner_id,
            channel_id=draft_id,
            action="resume",
            payload=ChannelLifecycleActionRequest(version=3),
            now=now + timedelta(seconds=30),
        )
        db.commit()
        _assert(
            resumed.status == ChannelStatus.ACTIVE.value
            and resumed.activated_at is not None,
            "Draft -> Archive -> Reactivate -> Resume must set activated_at cleanly.",
        )

    # 2. Two independent connections race PATCH /settings with identical version=1.
    barrier_settings = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _race_settings(tz: str) -> str:
        with factory() as db:
            barrier_settings.wait()
            try:
                update_channel_settings(
                    db,
                    owner_id=owner_id,
                    channel_id=draft_id,
                    payload=UpdateChannelSettingsRequest(
                        version=1,
                        timezone=tz,
                    ),
                    now=now + timedelta(seconds=40),
                )
                db.commit()
                return f"updated:{tz}"
            except ChannelVersionConflictError:
                db.rollback()
                return "version_conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_race_settings, "America/New_York")
        f2 = pool.submit(_race_settings, "Asia/Colombo")
        outcomes_s = [
            f1.result(timeout=_THREAD_TIMEOUT_SECONDS),
            f2.result(timeout=_THREAD_TIMEOUT_SECONDS),
        ]

    _assert(
        outcomes_s.count("version_conflict") == 1
        and len([o for o in outcomes_s if o.startswith("updated:")]) == 1,
        f"Expected 1 settings winner and 1 version_conflict, got {outcomes_s!r}.",
    )

    # 3. Simulate enabled automation and race archive vs stale/concurrent settings update (zero deadlocks).
    with factory() as db:
        cs = db.get(ChannelSettings, draft_id)
        _assert(cs is not None and cs.version == 2, "Settings version must be 2.")
        cs.automation_mode = AutomationMode.FULL_AUTO.value
        cs.auto_generate = True
        cs.auto_publish = True
        cs.require_manual_review = False
        db.commit()

    barrier_arch = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _race_archive() -> str:
        with factory() as db:
            barrier_arch.wait()
            transition_channel_lifecycle(
                db,
                owner_id=owner_id,
                channel_id=draft_id,
                action="archive",
                payload=ChannelLifecycleActionRequest(version=4),
                now=now + timedelta(seconds=50),
            )
            db.commit()
            return "archived"

    def _race_settings_vs_archive() -> str:
        with factory() as db:
            barrier_arch.wait()
            try:
                update_channel_settings(
                    db,
                    owner_id=owner_id,
                    channel_id=draft_id,
                    payload=UpdateChannelSettingsRequest(
                        version=2,
                        content_preferences=ContentPreferencesInput(tone="suspenseful"),
                    ),
                    now=now + timedelta(seconds=50),
                )
                db.commit()
                return "updated_before_archive"
            except ChannelArchivedError:
                db.rollback()
                return "blocked_archived"

    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(_race_archive)
        fs = pool.submit(_race_settings_vs_archive)
        arch_res = fa.result(timeout=_THREAD_TIMEOUT_SECONDS)
        set_res = fs.result(timeout=_THREAD_TIMEOUT_SECONDS)

    _assert(
        arch_res == "archived"
        and set_res in {"updated_before_archive", "blocked_archived"},
        f"Unexpected archive-vs-settings race outcome: arch={arch_res!r}, set={set_res!r}.",
    )

    with factory() as check_db:
        ch_final = check_db.get(Channel, draft_id)
        cs_final = check_db.get(ChannelSettings, draft_id)
        _assert(
            ch_final is not None
            and ch_final.status == ChannelStatus.ARCHIVED.value
            and cs_final is not None
            and cs_final.automation_mode == AutomationMode.MANUAL.value
            and cs_final.auto_generate is False
            and cs_final.auto_publish is False
            and cs_final.require_manual_review is True
            and cs_final.version >= 3,
            "Archive must always leave channel archived with automation disabled and bumped settings version.",
        )

        # Post-archive stale settings update must ALWAYS fail ChannelArchivedError.
        try:
            update_channel_settings(
                check_db,
                owner_id=owner_id,
                channel_id=draft_id,
                payload=UpdateChannelSettingsRequest(
                    version=2,
                    timezone="UTC",
                ),
                now=now + timedelta(seconds=60),
            )
            raise AssertionError("Archived channel settings update must fail.")
        except ChannelArchivedError:
            check_db.rollback()


def scenario_concurrent_schedule_automation_and_archive_races(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    """Verify PG 17 schedule-vs-automation version conflicts and archive-vs-full_auto lock safety."""
    now = datetime(2026, 12, 21, 18, 0, 0, tzinfo=UTC)
    owner_id = _seed_admin(factory, now=now)

    with factory() as db:
        ch = create_channel(
            db,
            owner_id=owner_id,
            payload=CreateChannelRequest(
                display_name="Schedule Race Channel",
                slug="schedule-race-channel",
            ),
            now=now,
        )
        ch_id = ch.id
        transition_channel_lifecycle(
            db,
            owner_id=owner_id,
            channel_id=ch_id,
            action="activate",
            payload=ChannelLifecycleActionRequest(version=1),
            now=now + timedelta(seconds=5),
        )
        db.commit()

    # 1. Race PUT /schedule vs PATCH /settings (automation) sharing settings.version=1.
    barrier_ver = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _race_schedule() -> str:
        with factory() as db:
            barrier_ver.wait()
            try:
                replace_channel_schedule(
                    db,
                    owner_id=owner_id,
                    channel_id=ch_id,
                    payload=ReplaceChannelScheduleRequest(
                        version=1,
                        slots=[
                            ScheduleSlotInput(
                                day_of_week=0, slot_time_local="12:00", enabled=True
                            ),
                            ScheduleSlotInput(
                                day_of_week=2, slot_time_local="18:30", enabled=True
                            ),
                        ],
                    ),
                    now=now + timedelta(seconds=10),
                )
                db.commit()
                return "schedule_won"
            except ChannelVersionConflictError:
                db.rollback()
                return "version_conflict"

    def _race_automation() -> str:
        with factory() as db:
            barrier_ver.wait()
            try:
                update_channel_settings(
                    db,
                    owner_id=owner_id,
                    channel_id=ch_id,
                    payload=UpdateChannelSettingsRequest(
                        version=1,
                        automation_mode="semi_auto",
                        auto_generate=True,
                        auto_publish=False,
                        require_manual_review=True,
                    ),
                    now=now + timedelta(seconds=10),
                )
                db.commit()
                return "automation_won"
            except ChannelVersionConflictError:
                db.rollback()
                return "version_conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        fs = pool.submit(_race_schedule)
        fa = pool.submit(_race_automation)
        outcomes = [
            fs.result(timeout=_THREAD_TIMEOUT_SECONDS),
            fa.result(timeout=_THREAD_TIMEOUT_SECONDS),
        ]

    _assert(
        outcomes.count("version_conflict") == 1
        and len([o for o in outcomes if o in {"schedule_won", "automation_won"}]) == 1,
        f"Expected 1 winner and 1 version_conflict between schedule & automation, got {outcomes!r}.",
    )

    # 2. Race archive vs full_auto auto_publish=True update; archive must ALWAYS leave automation disabled.
    barrier_arch = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _race_archive() -> str:
        with factory() as db:
            barrier_arch.wait()
            transition_channel_lifecycle(
                db,
                owner_id=owner_id,
                channel_id=ch_id,
                action="archive",
                payload=ChannelLifecycleActionRequest(version=2),
                now=now + timedelta(seconds=20),
            )
            db.commit()
            return "archived"

    def _race_enable_full_auto() -> str:
        with factory() as db:
            barrier_arch.wait()
            try:
                update_channel_settings(
                    db,
                    owner_id=owner_id,
                    channel_id=ch_id,
                    payload=UpdateChannelSettingsRequest(
                        version=2,
                        automation_mode="full_auto",
                        auto_generate=True,
                        auto_publish=True,
                        require_manual_review=False,
                    ),
                    now=now + timedelta(seconds=20),
                )
                db.commit()
                return "full_auto_before_archive"
            except ChannelArchivedError:
                db.rollback()
                return "blocked_archived"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_arch = pool.submit(_race_archive)
        f_auto = pool.submit(_race_enable_full_auto)
        arch_outcome = f_arch.result(timeout=_THREAD_TIMEOUT_SECONDS)
        auto_outcome = f_auto.result(timeout=_THREAD_TIMEOUT_SECONDS)

    _assert(
        arch_outcome == "archived"
        and auto_outcome in {"full_auto_before_archive", "blocked_archived"},
        f"Unexpected archive-vs-full_auto race outcome: {arch_outcome!r}, {auto_outcome!r}.",
    )

    with factory() as check_db:
        ch_final = check_db.get(Channel, ch_id)
        cs_final = check_db.get(ChannelSettings, ch_id)
        _assert(
            ch_final is not None
            and ch_final.status == ChannelStatus.ARCHIVED.value
            and cs_final is not None
            and cs_final.automation_mode == AutomationMode.MANUAL.value
            and cs_final.auto_generate is False
            and cs_final.auto_publish is False
            and cs_final.require_manual_review is True,
            "Archived channel must NEVER remain auto_publish=True or auto_generate=True after race.",
        )

        # Post-archive schedule replacement must ALWAYS fail ChannelArchivedError.
        try:
            replace_channel_schedule(
                check_db,
                owner_id=owner_id,
                channel_id=ch_id,
                payload=ReplaceChannelScheduleRequest(version=cs_final.version, slots=[]),
                now=now + timedelta(seconds=30),
            )
            raise AssertionError("Archived channel schedule replacement must fail.")
        except ChannelArchivedError:
            check_db.rollback()


def scenario_concurrent_destination_creation_and_version_conflicts(
    engine: Engine,
    factory: sessionmaker[Session],
) -> None:
    """Verify PG 17 exactly-once pending destination creation and destination version conflicts."""
    now = datetime(2026, 12, 21, 19, 0, 0, tzinfo=UTC)
    owner_id = _seed_admin(factory, now=now)

    with factory() as db:
        ch = create_channel(
            db,
            owner_id=owner_id,
            payload=CreateChannelRequest(
                display_name="Dest Race Channel",
                slug="dest-race-channel",
            ),
            now=now,
        )
        ch_id = ch.id
        db.commit()

    # 1. Two independent connections race to register a pending YouTube destination on the same channel.
    barrier_create = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _race_create_dest(label: str) -> str:
        with factory() as db:
            barrier_create.wait()
            try:
                acct = create_channel_destination(
                    db,
                    owner_id=owner_id,
                    channel_id=ch_id,
                    payload=CreateChannelDestinationRequest(
                        platform="youtube",
                        display_name=label,
                    ),
                    now=now + timedelta(seconds=5),
                )
                db.commit()
                return f"created:{acct.id}"
            except DestinationPlatformConflictError:
                db.rollback()
                return "platform_conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_race_create_dest, "YT Dest A")
        f2 = pool.submit(_race_create_dest, "YT Dest B")
        outcomes_create = [
            f1.result(timeout=_THREAD_TIMEOUT_SECONDS),
            f2.result(timeout=_THREAD_TIMEOUT_SECONDS),
        ]

    created_list = [o for o in outcomes_create if o.startswith("created:")]
    _assert(
        len(created_list) == 1 and outcomes_create.count("platform_conflict") == 1,
        f"Expected 1 created and 1 platform_conflict, got {outcomes_create!r}.",
    )
    dest_id = uuid.UUID(created_list[0].split(":", 1)[1])

    # 2. Race update vs disconnect with identical version=1.
    barrier_ver = threading.Barrier(2, timeout=_BARRIER_TIMEOUT_SECONDS)

    def _race_patch() -> str:
        with factory() as db:
            barrier_ver.wait()
            try:
                update_channel_destination(
                    db,
                    owner_id=owner_id,
                    channel_id=ch_id,
                    destination_id=dest_id,
                    payload=UpdateChannelDestinationRequest(
                        version=1,
                        display_name="YT Renamed",
                    ),
                    now=now + timedelta(seconds=10),
                )
                db.commit()
                return "updated"
            except (ChannelVersionConflictError, Exception) as exc:
                db.rollback()
                return type(exc).__name__

    def _race_disconnect() -> str:
        with factory() as db:
            barrier_ver.wait()
            try:
                disconnect_channel_destination(
                    db,
                    owner_id=owner_id,
                    channel_id=ch_id,
                    destination_id=dest_id,
                    payload=DisconnectChannelDestinationRequest(version=1),
                    now=now + timedelta(seconds=10),
                )
                db.commit()
                return "disconnected"
            except ChannelVersionConflictError:
                db.rollback()
                return "ChannelVersionConflictError"

    with ThreadPoolExecutor(max_workers=2) as pool:
        fp = pool.submit(_race_patch)
        fd = pool.submit(_race_disconnect)
        outcomes_ver = [
            fp.result(timeout=_THREAD_TIMEOUT_SECONDS),
            fd.result(timeout=_THREAD_TIMEOUT_SECONDS),
        ]

    winners = [o for o in outcomes_ver if o in {"updated", "disconnected"}]
    losers = [
        o
        for o in outcomes_ver
        if o in {"ChannelVersionConflictError", "ChannelInvalidTransitionError"}
    ]
    _assert(
        len(winners) == 1 and len(losers) == 1,
        f"Expected 1 winner and 1 conflict loser, got {outcomes_ver!r}.",
    )

    # 3. Ensure disconnected destination allows fresh replacement while preserving historical row.
    with factory() as db:
        acct_cur = db.get(SocialAccount, dest_id)
        _assert(acct_cur is not None and acct_cur.version == 2, "Version must advance to 2.")
        if acct_cur.status != SocialAccountStatus.DISCONNECTED.value:
            disconnect_channel_destination(
                db,
                owner_id=owner_id,
                channel_id=ch_id,
                destination_id=dest_id,
                payload=DisconnectChannelDestinationRequest(version=acct_cur.version),
                now=now + timedelta(seconds=15),
            )
            db.commit()

        replacement = create_channel_destination(
            db,
            owner_id=owner_id,
            channel_id=ch_id,
            payload=CreateChannelDestinationRequest(
                platform="youtube",
                display_name="YT Replacement",
            ),
            now=now + timedelta(seconds=20),
        )
        db.commit()
        _assert(
            replacement.id != dest_id
            and replacement.status == SocialAccountStatus.PENDING.value,
            "Replacement pending destination must preserve historical disconnected row.",
        )
        total_yt = db.execute(
            select(func.count(SocialAccount.id)).where(
                SocialAccount.channel_id == ch_id,
                SocialAccount.platform == "youtube",
            )
        ).scalar_one()
        _assert(int(total_yt) == 2, f"Expected 2 preserved rows (1 disconnected + 1 pending), got {total_yt}.")


SCENARIOS: tuple[tuple[str, Callable[[Engine, sessionmaker[Session]], None]], ...] = (
    ("schema_and_migration_consistency", scenario_schema_and_migration_consistency),
    (
        "concurrent_session_validation_revocation_and_rotation",
        scenario_concurrent_session_validation_revocation_and_rotation,
    ),
    (
        "password_change_racing_with_login",
        scenario_password_change_racing_with_login,
    ),
    (
        "concurrent_mfa_challenge_consumption",
        scenario_concurrent_mfa_challenge_consumption,
    ),
    (
        "concurrent_totp_replay_and_recovery_double_redemption",
        scenario_concurrent_totp_replay_and_recovery_double_redemption,
    ),
    (
        "recovery_regeneration_vs_session_revocation",
        scenario_recovery_regeneration_vs_session_revocation,
    ),
    (
        "concurrent_rate_limit_failure_increments",
        scenario_concurrent_rate_limit_failure_increments,
    ),
    (
        "rate_limit_cooldowns_and_window_boundaries",
        scenario_rate_limit_cooldowns_and_window_boundaries,
    ),
    (
        "rate_limit_reset_racing_with_failures",
        scenario_rate_limit_reset_racing_with_failures,
    ),
    (
        "rate_limit_cleanup_racing_with_active_bucket",
        scenario_rate_limit_cleanup_racing_with_active_bucket,
    ),
    (
        "channel_ownership_isolation",
        scenario_channel_ownership_isolation,
    ),
    (
        "transaction_rollback_and_db_constraints",
        scenario_transaction_rollback_and_db_constraints,
    ),
    (
        "concurrent_channel_slug_and_version_conflicts",
        scenario_concurrent_channel_slug_and_version_conflicts,
    ),
    (
        "concurrent_channel_settings_and_archive_races",
        scenario_concurrent_channel_settings_and_archive_races,
    ),
    (
        "concurrent_schedule_automation_and_archive_races",
        scenario_concurrent_schedule_automation_and_archive_races,
    ),
    (
        "concurrent_destination_creation_and_version_conflicts",
        scenario_concurrent_destination_creation_and_version_conflicts,
    ),
)


def main() -> int:
    """Execute all PostgreSQL 17 integration and concurrency scenarios in CI."""
    url = build_ci_database_url(os.environ)
    engine = create_engine(
        url,
        pool_size=8,
        max_overflow=4,
        pool_timeout=10,
        hide_parameters=True,
        connect_args={
            "connect_timeout": 10,
            "options": "-c statement_timeout=15000 -c lock_timeout=10000",
        },
    )
    factory = sessionmaker(
        bind=engine,
        class_=Session,
        autoflush=False,
        expire_on_commit=False,
    )
    executed = 0
    cleanup_authorized = False
    primary_error: BaseException | None = None
    try:
        with engine.connect() as conn:
            verify_target_identity(
                conn,
                require_empty_schema=False,
                allowed_tables=EXPECTED_HEAD_UPGRADED_TABLES,
            )
        _verify_all_app_tables_empty(engine)
        cleanup_authorized = True
        print(
            "OK: Verified migrated disposable PostgreSQL 17 CI target "
            f"(all {len(EXPECTED_HEAD_APP_TABLES)} tables empty)."
        )

        total = len(SCENARIOS)
        _assert(total > 0, "Scenario registry must not be empty.")

        for idx, (name, runner) in enumerate(SCENARIOS, start=1):
            _truncate_app_tables(engine)
            runner(engine, factory)
            executed += 1
            print(f"OK: [{idx}/{total}] {name}")
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        try:
            if cleanup_authorized:
                try:
                    _truncate_app_tables(engine)
                except Exception as cleanup_exc:
                    if primary_error is not None:
                        primary_error.add_note(
                            f"Post-run cleanup also failed: {type(cleanup_exc).__name__}"
                        )
                        print(
                            "ERROR: Post-run table cleanup failed after primary error "
                            f"({type(cleanup_exc).__name__}).",
                            file=sys.stderr,
                        )
                    else:
                        raise
        finally:
            engine.dispose()

    _assert(
        executed == len(SCENARIOS),
        f"Expected all {len(SCENARIOS)} scenarios to execute, ran {executed}.",
    )
    print(
        f"ALL {executed} POSTGRESQL 17 AUTH INTEGRATION & CONCURRENCY SCENARIOS PASSED."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
