"""Offline tests for database configuration, TLS validation, engine, and sessions."""

from concurrent.futures import ThreadPoolExecutor
import io
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Session

from app.core.config import Settings, normalize_database_url
from app.db.base import Base
from app.db.check import run_database_check
from app.db.session import DatabaseManager, DatabaseNotConfiguredError, get_db
from app.main import create_app


def _make_mock_engine() -> tuple[MagicMock, MagicMock, MagicMock]:
    """Build a mock Engine with context-managed connection and transaction."""
    fake_engine = MagicMock()
    fake_conn = MagicMock()
    fake_tx = MagicMock()
    fake_engine.connect.return_value.__enter__.return_value = fake_conn
    fake_conn.begin.return_value.__enter__.return_value = fake_tx
    return fake_engine, fake_conn, fake_tx


def test_declarative_base_is_sqlalchemy_2_base_with_naming_convention() -> None:
    """Shared Base is a SQLAlchemy 2.x DeclarativeBase with naming conventions."""
    assert issubclass(Base, DeclarativeBase)
    assert "pk" in Base.metadata.naming_convention
    assert "fk" in Base.metadata.naming_convention


def test_database_settings_defaults() -> None:
    """Database configuration defaults are conservative and DATABASE_URL is optional."""
    settings = Settings(_env_file=None)
    assert settings.database_url is None
    assert settings.get_database_url() is None
    assert settings.db_pool_size == 2
    assert settings.db_max_overflow == 1
    assert settings.db_pool_size + settings.db_max_overflow == 3
    assert settings.db_pool_timeout == 10
    assert settings.db_connect_timeout == 10
    assert settings.db_statement_timeout == 5
    assert settings.db_echo is False


def test_database_manager_enforces_conservative_connection_pool_budget() -> None:
    """FastAPI engine passes pool_size=2, max_overflow=1 (max 3/process; 5 w/ 1 worker, 8 w/ 2)."""
    settings = Settings(
        database_url="postgresql+psycopg://fakeuser:fakepass@127.0.0.1:5432/viralflow_test",
        _env_file=None,
    )
    manager = DatabaseManager(settings)
    fake_engine = MagicMock()
    with patch("app.db.session.create_engine", return_value=fake_engine) as mock_create:
        engine = manager.get_engine()
        assert engine is fake_engine
        _, kwargs = mock_create.call_args
        assert kwargs["pool_size"] == 2
        assert kwargs["max_overflow"] == 1
        assert kwargs["pool_pre_ping"] is True
        assert kwargs["hide_parameters"] is True
        fastapi_max = kwargs["pool_size"] + kwargs["max_overflow"]
        worker_max = 2  # WorkerSettings defaults: pool_size=2, max_overflow=0
        assert fastapi_max == 3
        assert fastapi_max + worker_max == 5
        assert (2 * fastapi_max) + worker_max == 8
    manager.dispose()


def test_blank_database_url_normalizes_to_none() -> None:
    """Blank or whitespace-only DATABASE_URL values are treated as unset."""
    assert Settings(database_url="", _env_file=None).database_url is None
    assert Settings(database_url="   ", _env_file=None).database_url is None


@pytest.mark.parametrize("sslmode", ["require", "verify-ca", "verify-full"])
def test_valid_remote_secure_postgresql_urls_normalize_to_psycopg(
    sslmode: str,
) -> None:
    """Remote postgresql:// URLs with secure TLS modes normalize to Psycopg 3."""
    raw = (
        f"postgresql://fakeuser:fakepass@db.example.invalid:5432/viralflow_dev"
        f"?sslmode={sslmode}"
    )
    settings = Settings(database_url=raw, _env_file=None)

    url = settings.get_database_url()
    assert url is not None
    assert url.drivername == "postgresql+psycopg"
    assert url.username == "fakeuser"
    assert url.password == "fakepass"
    assert url.host == "db.example.invalid"
    assert url.port == 5432
    assert url.database == "viralflow_dev"
    assert url.query["sslmode"] == sslmode


def test_psycopg_url_is_accepted_and_preserved() -> None:
    """Explicit postgresql+psycopg:// remote URLs with secure TLS remain valid."""
    raw = (
        "postgresql+psycopg://fakeuser:fakepass@db.example.invalid:5432/"
        "viralflow_dev?sslmode=require&channel_binding=require"
    )
    settings = Settings(database_url=raw, _env_file=None)

    url = settings.get_database_url()
    assert url is not None
    assert url.drivername == "postgresql+psycopg"
    assert url.host == "db.example.invalid"
    assert url.database == "viralflow_dev"
    assert url.query["sslmode"] == "require"
    assert url.query["channel_binding"] == "require"


def test_url_encoded_password_and_valid_ssl_query_parameters_are_preserved() -> None:
    """URL-encoded special characters and valid libpq TLS options survive normalization."""
    raw = (
        "postgresql://fake_user:p%40ss%3Aw%2Ford%25%23!@ep-example.invalid:5432/"
        "viralflow_dev?sslmode=verify-full&channel_binding=require&sslrootcert=system"
    )
    settings = Settings(database_url=raw, _env_file=None)

    url = settings.get_database_url()
    assert url is not None
    assert url.drivername == "postgresql+psycopg"
    assert url.username == "fake_user"
    assert url.password == "p@ss:w/ord%#!"
    assert url.query["sslmode"] == "verify-full"
    assert url.query["channel_binding"] == "require"
    assert url.query["sslrootcert"] == "system"


@pytest.mark.parametrize(
    "local_url",
    [
        "postgresql://fakeuser:fakepass@localhost:5432/viralflow_dev",
        "postgresql://fakeuser:fakepass@127.0.0.1:5432/viralflow_dev",
        "postgresql://fakeuser:fakepass@[::1]:5432/viralflow_dev",
    ],
)
def test_local_loopback_urls_are_allowed_without_sslmode(local_url: str) -> None:
    """Localhost and loopback addresses are explicitly allowed without remote TLS."""
    settings = Settings(database_url=local_url, _env_file=None)
    url = settings.get_database_url()
    assert url is not None
    assert url.drivername == "postgresql+psycopg"


@pytest.mark.parametrize(
    "insecure_url",
    [
        "postgresql://fakeuser:FAKE_TLS_PASS@db.example.invalid:5432/appdb",
        "postgresql://fakeuser:FAKE_TLS_PASS@db.example.invalid:5432/appdb?sslmode=disable",
        "postgresql://fakeuser:FAKE_TLS_PASS@db.example.invalid:5432/appdb?sslmode=allow",
        "postgresql://fakeuser:FAKE_TLS_PASS@db.example.invalid:5432/appdb?sslmode=prefer",
        "postgresql://fakeuser:FAKE_TLS_PASS@db.example.invalid:5432/appdb?sslmode=bogus",
        "postgresql://fakeuser:FAKE_TLS_PASS@db.example.invalid:5432/appdb?sslmode=require&sslmode=disable",
        "postgresql://fakeuser:FAKE_TLS_PASS@localhost:5432/appdb?host=db.example.invalid",
        "postgresql://fakeuser:FAKE_TLS_PASS@localhost:5432/appdb?hostaddr=203.0.113.10",
        "postgresql://fakeuser:FAKE_TLS_PASS@localhost,db.example.invalid:5432/appdb",
    ],
)
def test_insecure_remote_urls_and_bypasses_are_rejected_without_leaking_secrets(
    insecure_url: str,
) -> None:
    """Insecure remote TLS settings and query bypass attempts fail safely."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(database_url=insecure_url, _env_file=None)

    rendered = str(exc_info.value) + repr(exc_info.value)
    assert "FAKE_TLS_PASS" not in rendered
    assert "db.example.invalid" not in rendered
    assert "input_value=" not in rendered


@pytest.mark.parametrize(
    "incompatible_url",
    [
        "postgresql://fakeuser:FAKE_SSL_PASS@db.example.invalid:5432/appdb?sslmode=require&sslrootcert=system",
        "postgresql://fakeuser:FAKE_SSL_PASS@db.example.invalid:5432/appdb?sslmode=verify-ca&sslrootcert=system",
        "postgresql://fakeuser:FAKE_SSL_PASS@localhost:5432/appdb?sslrootcert=system",
        "postgresql://fakeuser:FAKE_SSL_PASS@localhost:5432/appdb?sslmode=disable&sslrootcert=/etc/ssl/ca.crt",
        "postgresql://fakeuser:FAKE_SSL_PASS@localhost:5432/appdb?sslmode=disable&channel_binding=require",
    ],
)
def test_incompatible_ssl_combinations_are_rejected_without_leaking_secrets(
    incompatible_url: str,
) -> None:
    """Incompatible libpq SSL parameter combinations fail validation cleanly."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(database_url=incompatible_url, _env_file=None)

    rendered = str(exc_info.value) + repr(exc_info.value)
    assert "FAKE_SSL_PASS" not in rendered
    assert "input_value=" not in rendered


@pytest.mark.parametrize(
    "bad_url",
    [
        "sqlite:///local.db",
        "mysql://fakeuser:FAKE_BAD_PASS@localhost:3306/db",
        "postgresql+psycopg2://fakeuser:FAKE_BAD_PASS@localhost:5432/db",
        "http://fakeuser:FAKE_BAD_PASS@example.invalid/db",
        "postgresql://",
        "not-a-url-at-all-FAKE_BAD_PASS",
    ],
)
def test_unsupported_or_malformed_database_url_rejected_without_leaking_secret(
    bad_url: str,
) -> None:
    """Unsupported schemes or malformed URLs fail validation without exposing secrets."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(database_url=bad_url, _env_file=None)

    rendered = str(exc_info.value) + repr(exc_info.value)
    assert "FAKE_BAD_PASS" not in rendered
    assert "input_value=" not in rendered


def test_normalize_database_url_rejects_unsupported_scheme_directly() -> None:
    """Direct normalize_database_url rejects non-PostgreSQL schemes safely."""
    with pytest.raises(ValueError, match="Unsupported DATABASE_URL scheme"):
        normalize_database_url("sqlite:///viralflow.db")


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    [
        ("db_pool_size", 0),
        ("db_pool_size", -1),
        ("db_pool_size", 50),
        ("db_max_overflow", -1),
        ("db_max_overflow", 50),
        ("db_pool_timeout", 0),
        ("db_pool_timeout", -5),
        ("db_pool_timeout", 500),
        ("db_connect_timeout", 0),
        ("db_connect_timeout", -5),
        ("db_connect_timeout", 500),
        ("db_statement_timeout", 0),
        ("db_statement_timeout", -5),
        ("db_statement_timeout", 500),
    ],
)
def test_invalid_pool_and_timeout_settings_rejected(
    field_name: str,
    invalid_value: int,
) -> None:
    """Out-of-bounds pool sizes and timeouts raise ValidationError."""
    with pytest.raises(ValidationError):
        Settings(**{field_name: invalid_value}, _env_file=None)


def test_database_manager_is_lazy_on_init_and_app_startup_and_shutdown() -> None:
    """Startup and shutdown without DB usage never create a SQLAlchemy engine."""
    settings = Settings(
        database_url=(
            "postgresql://fakeuser:fakepass@db.example.invalid:5432/testdb"
            "?sslmode=require"
        ),
        _env_file=None,
    )
    with patch("app.db.session.create_engine") as mock_create_engine:
        manager = DatabaseManager(settings)
        assert manager.is_configured is True
        assert manager.has_engine is False
        mock_create_engine.assert_not_called()

        with TestClient(create_app(settings=settings)) as client:
            assert client.get("/health").status_code == 200
            mock_create_engine.assert_not_called()

        mock_create_engine.assert_not_called()


def test_engine_creation_reuses_single_instance_with_expected_pool_options() -> None:
    """DatabaseManager creates one engine with pool/timeout/security options and reuses it."""
    settings = Settings(
        database_url=(
            "postgresql://fakeuser:fakepass@db.example.invalid:5432/testdb"
            "?sslmode=require"
        ),
        db_pool_size=3,
        db_max_overflow=2,
        db_pool_timeout=15,
        db_connect_timeout=8,
        db_echo=False,
        _env_file=None,
    )
    fake_engine = MagicMock()
    manager = DatabaseManager(settings)

    with patch(
        "app.db.session.create_engine",
        return_value=fake_engine,
    ) as mock_create_engine:
        with ThreadPoolExecutor(max_workers=4) as executor:
            engines = list(executor.map(lambda _: manager.get_engine(), range(8)))

    assert all(engine is fake_engine for engine in engines)
    assert manager.has_engine is True
    mock_create_engine.assert_called_once()
    args, kwargs = mock_create_engine.call_args
    assert args[0].drivername == "postgresql+psycopg"
    assert args[0].query["sslmode"] == "require"
    assert kwargs["pool_size"] == 3
    assert kwargs["max_overflow"] == 2
    assert kwargs["pool_timeout"] == 15
    assert kwargs["pool_pre_ping"] is True
    assert kwargs["echo"] is False
    assert kwargs["hide_parameters"] is True
    assert kwargs["connect_args"] == {"connect_timeout": 8}


def test_check_connection_applies_local_statement_timeout_executes_select_1_and_releases() -> None:
    """check_connection sets transaction-local statement_timeout, runs SELECT 1, and releases."""
    settings = Settings(
        database_url=(
            "postgresql://fakeuser:fakepass@db.example.invalid:5432/testdb"
            "?sslmode=require"
        ),
        db_statement_timeout=7,
        _env_file=None,
    )
    fake_engine, fake_conn, _ = _make_mock_engine()
    manager = DatabaseManager(settings)

    with patch("app.db.session.create_engine", return_value=fake_engine):
        manager.check_connection()

    assert fake_conn.execute.call_count == 2
    first_sql = str(fake_conn.execute.call_args_list[0].args[0])
    first_params = fake_conn.execute.call_args_list[0].args[1]
    second_sql = str(fake_conn.execute.call_args_list[1].args[0])
    assert "set_config('statement_timeout', :timeout_ms, true)" in first_sql
    assert first_params == {"timeout_ms": "7000"}
    assert second_sql == "SELECT 1"
    fake_conn.begin.assert_called_once()
    fake_engine.connect.return_value.__exit__.assert_called_once()


def test_check_connection_releases_connection_on_query_failure() -> None:
    """Connection context exits cleanly even when SELECT 1 or timeout raises."""
    settings = Settings(
        database_url=(
            "postgresql://fakeuser:fakepass@db.example.invalid:5432/testdb"
            "?sslmode=require"
        ),
        _env_file=None,
    )
    fake_engine, fake_conn, _ = _make_mock_engine()
    fake_conn.execute.side_effect = [
        MagicMock(),
        OperationalError("SELECT 1", {}, Exception("canceling statement due to statement timeout")),
    ]
    manager = DatabaseManager(settings)

    with patch("app.db.session.create_engine", return_value=fake_engine):
        with pytest.raises(OperationalError):
            manager.check_connection()

    fake_conn.begin.return_value.__exit__.assert_called_once()
    fake_engine.connect.return_value.__exit__.assert_called_once()


def test_get_engine_raises_when_database_not_configured() -> None:
    """Requesting an engine without DATABASE_URL raises DatabaseNotConfiguredError."""
    manager = DatabaseManager(Settings(_env_file=None))
    with pytest.raises(DatabaseNotConfiguredError):
        manager.get_engine()


def test_session_scope_closes_without_auto_commit_on_success() -> None:
    """session_scope yields a Session, does not auto-commit, and always closes it."""
    fake_session = MagicMock(spec=Session)
    fake_factory = MagicMock(return_value=fake_session)
    manager = DatabaseManager(
        Settings(
            database_url=(
                "postgresql://fakeuser:fakepass@db.example.invalid/testdb"
                "?sslmode=require"
            ),
            _env_file=None,
        )
    )

    with patch.object(manager, "get_session_factory", return_value=fake_factory):
        with manager.session_scope() as session:
            assert session is fake_session

    fake_session.commit.assert_not_called()
    fake_session.rollback.assert_not_called()
    fake_session.close.assert_called_once()


def test_session_scope_rolls_back_and_closes_on_exception() -> None:
    """session_scope rolls back and closes the session when an exception occurs."""
    fake_session = MagicMock(spec=Session)
    fake_factory = MagicMock(return_value=fake_session)
    manager = DatabaseManager(
        Settings(
            database_url=(
                "postgresql://fakeuser:fakepass@db.example.invalid/testdb"
                "?sslmode=require"
            ),
            _env_file=None,
        )
    )

    with patch.object(manager, "get_session_factory", return_value=fake_factory):
        with pytest.raises(RuntimeError, match="boom"):
            with manager.session_scope():
                raise RuntimeError("boom")

    fake_session.commit.assert_not_called()
    fake_session.rollback.assert_called_once()
    fake_session.close.assert_called_once()


def test_get_db_dependency_creates_distinct_sessions_per_call() -> None:
    """get_db yields a new request-scoped session per invocation and closes it."""
    first_session = MagicMock(spec=Session)
    second_session = MagicMock(spec=Session)
    fake_factory = MagicMock(side_effect=[first_session, second_session])
    manager = DatabaseManager(
        Settings(
            database_url=(
                "postgresql://fakeuser:fakepass@db.example.invalid/testdb"
                "?sslmode=require"
            ),
            _env_file=None,
        )
    )

    with patch.object(manager, "get_session_factory", return_value=fake_factory):
        gen1 = get_db(manager)
        assert next(gen1) is first_session
        with pytest.raises(StopIteration):
            next(gen1)

        gen2 = get_db(manager)
        assert next(gen2) is second_session
        with pytest.raises(StopIteration):
            next(gen2)

    assert first_session is not second_session
    first_session.close.assert_called_once()
    second_session.close.assert_called_once()


def test_dispose_and_independent_application_lifecycles() -> None:
    """Each FastAPI app owns an independent DatabaseManager disposed on shutdown."""
    settings_a = Settings(
        database_url="postgresql://usera:passa@db-a.invalid:5432/dba?sslmode=require",
        _env_file=None,
    )
    settings_b = Settings(
        database_url="postgresql://userb:passb@db-b.invalid:5432/dbb?sslmode=require",
        _env_file=None,
    )
    engine_a = MagicMock()
    engine_b = MagicMock()

    app_a = create_app(settings=settings_a)
    app_b = create_app(settings=settings_b)
    assert app_a.state.db_manager is not app_b.state.db_manager

    with patch("app.db.session.create_engine", side_effect=[engine_a, engine_b]):
        with TestClient(app_a):
            assert app_a.state.db_manager.get_engine() is engine_a
            assert app_b.state.db_manager.get_engine() is engine_b
        engine_a.dispose.assert_called_once()
        engine_b.dispose.assert_not_called()
        assert app_a.state.db_manager.has_engine is False
        assert app_b.state.db_manager.has_engine is True

        app_b.state.db_manager.dispose()
        engine_b.dispose.assert_called_once()
        app_b.state.db_manager.dispose()
        engine_b.dispose.assert_called_once()


def test_lifespan_disposes_engine_on_exceptional_termination() -> None:
    """Engine disposal runs in lifespan finally even if an exception aborts the context."""
    settings = Settings(
        database_url="postgresql://user:pass@db.example.invalid:5432/appdb?sslmode=require",
        _env_file=None,
    )
    fake_engine = MagicMock()
    application = create_app(settings=settings)

    with patch("app.db.session.create_engine", return_value=fake_engine):
        with pytest.raises(RuntimeError, match="forced shutdown failure"):
            with TestClient(application):
                assert application.state.db_manager.get_engine() is fake_engine
                raise RuntimeError("forced shutdown failure")

    fake_engine.dispose.assert_called_once()
    assert application.state.db_manager.has_engine is False


def test_cli_database_check_unconfigured_returns_nonzero() -> None:
    """CLI check returns exit code 1 with sanitized output when unconfigured."""
    out = io.StringIO()
    err = io.StringIO()
    rc = run_database_check(Settings(_env_file=None), stdout=out, stderr=err)
    assert rc == 1
    assert "not configured" in err.getvalue()


def test_cli_database_check_success_executes_select_1_and_disposes() -> None:
    """CLI check executes bounded SELECT 1, returns 0, and disposes the engine."""
    settings = Settings(
        database_url=(
            "postgresql://fakeuser:FAKE_CLI_PASS@db.invalid:5432/testdb"
            "?sslmode=require"
        ),
        _env_file=None,
    )
    fake_engine, fake_conn, _ = _make_mock_engine()
    out = io.StringIO()
    err = io.StringIO()

    with patch("app.db.session.create_engine", return_value=fake_engine):
        rc = run_database_check(settings, stdout=out, stderr=err)

    assert rc == 0
    assert "succeeded" in out.getvalue()
    assert "FAKE_CLI_PASS" not in out.getvalue()
    executed_sql = [str(call.args[0]) for call in fake_conn.execute.call_args_list]
    assert any("set_config('statement_timeout', :timeout_ms, true)" in sql for sql in executed_sql)
    assert "SELECT 1" in executed_sql
    fake_engine.connect.assert_called_once()
    fake_engine.dispose.assert_called_once()


def test_cli_database_check_failure_redacts_secrets_and_disposes() -> None:
    """CLI check returns 1 on DB failure without leaking credentials and disposes."""
    settings = Settings(
        database_url=(
            "postgresql://fakeuser:FAKE_CLI_SECRET@db.invalid:5432/testdb"
            "?sslmode=require"
        ),
        _env_file=None,
    )
    fake_engine = MagicMock()
    fake_engine.connect.side_effect = OperationalError(
        "SELECT 1",
        {},
        Exception("connection failed for FAKE_CLI_SECRET at db.invalid"),
    )
    out = io.StringIO()
    err = io.StringIO()

    with patch("app.db.session.create_engine", return_value=fake_engine):
        rc = run_database_check(settings, stdout=out, stderr=err)

    combined = out.getvalue() + err.getvalue()
    assert rc == 1
    assert "OperationalError" in combined
    assert "FAKE_CLI_SECRET" not in combined
    assert "db.invalid" not in combined
    fake_engine.dispose.assert_called_once()
