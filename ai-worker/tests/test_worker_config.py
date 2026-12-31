"""Unit tests for standalone AI Worker configuration validation (VF-041)."""

from __future__ import annotations

from pathlib import Path

from pydantic import ValidationError
import pytest

from worker.config import WorkerAppEnvironment, WorkerSettings


def test_worker_settings_conservative_defaults() -> None:
    """Defaults match ADR-0004 and Issue #46 2 vCPU / 2 GiB RAM resource budget."""
    settings = WorkerSettings(_env_file=None)
    assert settings.app_env is WorkerAppEnvironment.DEVELOPMENT
    assert settings.database_url is None
    assert settings.worker_name == "viralflow-worker"
    assert settings.worker_max_concurrency == 1
    assert settings.worker_db_pool_size == 2
    assert settings.worker_db_max_overflow == 0
    assert settings.worker_poll_min_seconds == 2
    assert settings.worker_poll_max_seconds == 30
    assert settings.worker_lease_seconds == 90
    assert settings.worker_heartbeat_interval_seconds == 25
    assert settings.worker_shutdown_grace_seconds == 30
    assert settings.worker_idle_exit_seconds == 120
    assert settings.worker_min_free_disk_mib == 512
    assert settings.enable_mock_handlers is False
    assert settings.mock_handlers_allowed is False


def test_worker_settings_environment_precedence_over_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit environment variables take precedence over values in .env files."""
    env_file = tmp_path / "worker.env"
    env_file.write_text(
        "WORKER_NAME=from-file\nWORKER_MAX_CONCURRENCY=2\nWORKER_POLL_MIN_SECONDS=3\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("WORKER_NAME", "from-env")
    monkeypatch.setenv("WORKER_MAX_CONCURRENCY", "3")

    settings = WorkerSettings(_env_file=env_file)
    assert settings.worker_name == "from-env"
    assert settings.worker_max_concurrency == 3
    assert settings.worker_poll_min_seconds == 3


def test_worker_settings_numeric_and_cross_field_boundaries() -> None:
    """Enforces concurrency <= 4, poll_min <= poll_max, and heartbeat < lease/2."""
    # Max concurrency cap = 4.
    assert WorkerSettings(_env_file=None, worker_max_concurrency=4).worker_max_concurrency == 4
    invalid_concurrencies: tuple[int, ...] = (5, 0)
    for invalid_concurrency in invalid_concurrencies:
        with pytest.raises(ValidationError):
            WorkerSettings(_env_file=None, worker_max_concurrency=invalid_concurrency)

    # Poll min must not exceed poll max.
    with pytest.raises(ValidationError, match="WORKER_POLL_MIN_SECONDS"):
        WorkerSettings(_env_file=None, worker_poll_min_seconds=40, worker_poll_max_seconds=30)

    # Heartbeat interval must stay strictly below half of lease duration.
    with pytest.raises(ValidationError, match="WORKER_HEARTBEAT_INTERVAL_SECONDS"):
        WorkerSettings(
            _env_file=None,
            worker_lease_seconds=60,
            worker_heartbeat_interval_seconds=30,
        )

    # Control characters in worker_name or temp_dir are rejected.
    with pytest.raises(ValidationError):
        WorkerSettings(_env_file=None, worker_name="bad\nworker")
    with pytest.raises(ValidationError):
        WorkerSettings(_env_file=None, worker_temp_dir="/tmp/bad\x00dir")


def test_worker_settings_tls_enforcement_and_secret_redaction() -> None:
    """Remote hosts require secure sslmode; loopback allowed locally; credentials never leak."""
    # Loopback without sslmode succeeds and normalizes to postgresql+psycopg.
    local = WorkerSettings(
        _env_file=None,
        database_url="postgresql://w:LocalSyntheticPw@127.0.0.1:5432/viralflow",
    )
    url = local.get_database_url()
    assert url is not None and url.drivername == "postgresql+psycopg"
    assert "LocalSyntheticPw" not in repr(local)

    # Remote host with sslmode=require succeeds.
    remote_ok = WorkerSettings(
        _env_file=None,
        database_url="postgresql://w:RemoteSyntheticPw@db.example.com:5432/viralflow?sslmode=require",
    )
    assert remote_ok.get_database_url() is not None
    assert "RemoteSyntheticPw" not in repr(remote_ok)

    # Remote host without sslmode or with sslmode=disable fails closed without echoing password.
    with pytest.raises(ValidationError) as exc_info:
        WorkerSettings(
            _env_file=None,
            database_url="postgresql://w:TopSecretDbPass99@db.example.com:5432/viralflow",
        )
    assert "TopSecretDbPass99" not in str(exc_info.value)

    with pytest.raises(ValidationError):
        WorkerSettings(
            _env_file=None,
            database_url="postgresql://w:pw@db.example.com:5432/viralflow?sslmode=disable",
        )

    # Blank database_url normalizes to None.
    assert WorkerSettings(_env_file=None, database_url="   ").database_url is None


def test_worker_settings_production_mock_lockout_and_helpers() -> None:
    """Production strictly rejects ENABLE_MOCK_HANDLERS=true; worker_id and policy map cleanly."""
    with pytest.raises(ValidationError, match="ENABLE_MOCK_HANDLERS"):
        WorkerSettings(
            _env_file=None,
            app_env="production",
            enable_mock_handlers=True,
        )

    dev_mock = WorkerSettings(
        _env_file=None,
        app_env="development",
        enable_mock_handlers=True,
        worker_name="ViralFlow Local Worker",
    )
    assert dev_mock.mock_handlers_allowed is True
    worker_id = dev_mock.build_worker_id(instance_suffix="abc123")
    assert worker_id == "ViralFlow-Local-Worker-abc123"
    assert len(worker_id) <= 128

    queue_policy = dev_mock.to_queue_policy_config()
    assert queue_policy.mock_execution_allowed is True
    assert queue_policy.default_lease_seconds == 90
