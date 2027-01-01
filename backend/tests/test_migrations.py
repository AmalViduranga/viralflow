"""Offline behavioral tests for the ViralFlow Alembic migration framework."""

import ast
import hashlib
import importlib.util
import io
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from unittest.mock import MagicMock, patch

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from app.core.config import BACKEND_DIR, LogLevel, Settings
from app.core.logging import APP_LOGGER_NAME, CONSOLE_HANDLER_NAME, configure_logging
from app.db import models as db_models
from app.db.base import Base
from app.db.migrations import (
    OFFLINE_POSTGRESQL_URL,
    create_migration_engine,
    get_migration_database_url,
)
from app.db.session import DatabaseNotConfiguredError
from app.main import create_app

ALEMBIC_INI_PATH = BACKEND_DIR / "alembic.ini"
ALEMBIC_SCRIPT_DIR = BACKEND_DIR / "alembic"
ALEMBIC_TEMPLATE_FILES: tuple[str, ...] = ("env.py", "script.py.mako", "README")


def _create_isolated_alembic_dir(
    tmp_path: Path,
    *,
    source_alembic_dir: Path = ALEMBIC_SCRIPT_DIR,
    dir_name: str = "alembic",
) -> Path:
    """Create an isolated temporary Alembic script directory with an empty versions/."""
    temp_dir = tmp_path / dir_name
    temp_dir.mkdir(parents=True, exist_ok=True)
    for filename in ALEMBIC_TEMPLATE_FILES:
        shutil.copy2(source_alembic_dir / filename, temp_dir / filename)
    (temp_dir / "versions").mkdir(exist_ok=True)
    return temp_dir


def _write_temp_revision(
    versions_dir: Path,
    *,
    revision_id: str,
    down_revision: str | None,
    table_name: str,
) -> Path:
    """Write a temporary Alembic revision creating and dropping a probe table."""
    revision_file = versions_dir / f"{revision_id}_{table_name}.py"
    down_rev_repr = repr(down_revision)
    revision_file.write_text(
        f'"""Temporary test revision {revision_id}.\n\n'
        f"Revision ID: {revision_id}\n"
        f"Revises: {down_revision or ''}\n"
        "Create Date: 2026-01-01 00:00:00\n"
        '"""\n\n'
        "from typing import Sequence, Union\n\n"
        "from alembic import op\n"
        "import sqlalchemy as sa\n\n"
        f"revision: str = {revision_id!r}\n"
        f"down_revision: Union[str, Sequence[str], None] = {down_rev_repr}\n"
        "branch_labels: Union[str, Sequence[str], None] = None\n"
        "depends_on: Union[str, Sequence[str], None] = None\n\n\n"
        "def upgrade() -> None:\n"
        "    op.create_table(\n"
        f"        {table_name!r},\n"
        '        sa.Column("id", sa.Integer(), primary_key=True),\n'
        '        sa.Column("slug", sa.String(length=64), nullable=False, unique=True),\n'
        "    )\n\n\n"
        "def downgrade() -> None:\n"
        f"    op.drop_table({table_name!r})\n",
        encoding="utf-8",
    )
    return revision_file


def _snapshot_directory(directory: Path) -> dict[str, bytes]:
    """Capture relative filenames and contents of a directory for invariance checks."""
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


def _assert_linear_or_empty_revision_graph(script: ScriptDirectory) -> None:
    """Assert that a revision graph is either empty or strictly single-head linear."""
    heads = script.get_heads()
    bases = script.get_bases()
    revisions = list(script.walk_revisions())

    assert len(heads) <= 1, f"Multiple migration heads detected: {heads}"
    assert len(bases) <= 1, f"Multiple migration roots detected: {bases}"
    if revisions:
        assert len(heads) == 1
        assert len(bases) == 1
        for rev in revisions:
            assert not rev.is_branch_point, f"Unexpected branch point: {rev.revision}"
            assert not rev.is_merge_point, f"Unexpected merge point: {rev.revision}"
    else:
        assert heads == []
        assert bases == []


def _build_alembic_config(
    *,
    script_location: Path = ALEMBIC_SCRIPT_DIR,
    settings: object = ...,
    connection: object = ...,
    configure_logger: bool = False,
) -> Config:
    """Create an Alembic Config pointing at the requested script directory."""
    cfg = Config(str(ALEMBIC_INI_PATH))
    cfg.set_main_option("script_location", str(script_location))
    cfg.attributes["configure_logger"] = configure_logger
    if settings is not ...:
        cfg.attributes["settings"] = settings
    if connection is not ...:
        cfg.attributes["connection"] = connection
    return cfg


def test_alembic_config_has_no_hardcoded_url_and_discovers_script_directory() -> None:
    """alembic.ini omits sqlalchemy.url and resolves backend/alembic cleanly."""
    cfg = Config(str(ALEMBIC_INI_PATH))
    assert cfg.get_main_option("sqlalchemy.url") is None

    script = ScriptDirectory.from_config(cfg)
    assert Path(script.dir).resolve() == ALEMBIC_SCRIPT_DIR.resolve()
    assert (ALEMBIC_SCRIPT_DIR / "versions").is_dir()


def test_permanent_revision_graph_is_valid_empty_or_linear() -> None:
    """Permanent repository migration history is either empty or single-head linear."""
    cfg = Config(str(ALEMBIC_INI_PATH))
    script = ScriptDirectory.from_config(cfg)
    _assert_linear_or_empty_revision_graph(script)


def test_revision_graph_validation_allows_empty_history(tmp_path: Path) -> None:
    """An isolated empty migration history passes linear graph validation."""
    temp_dir = _create_isolated_alembic_dir(tmp_path)
    script = ScriptDirectory.from_config(_build_alembic_config(script_location=temp_dir))
    _assert_linear_or_empty_revision_graph(script)
    assert list(script.walk_revisions()) == []


def test_revision_graph_validation_allows_single_revision(tmp_path: Path) -> None:
    """A single valid revision passes linear graph validation."""
    temp_dir = _create_isolated_alembic_dir(tmp_path)
    _write_temp_revision(
        temp_dir / "versions",
        revision_id="0001_init",
        down_revision=None,
        table_name="temp_single_table",
    )
    script = ScriptDirectory.from_config(_build_alembic_config(script_location=temp_dir))
    _assert_linear_or_empty_revision_graph(script)
    assert script.get_heads() == ["0001_init"]


def test_revision_graph_validation_allows_sequential_revisions(tmp_path: Path) -> None:
    """Sequential linear revisions pass graph validation with one head and one base."""
    temp_dir = _create_isolated_alembic_dir(tmp_path)
    versions_dir = temp_dir / "versions"
    _write_temp_revision(
        versions_dir,
        revision_id="0001_first",
        down_revision=None,
        table_name="temp_first_table",
    )
    _write_temp_revision(
        versions_dir,
        revision_id="0002_second",
        down_revision="0001_first",
        table_name="temp_second_table",
    )

    script = ScriptDirectory.from_config(_build_alembic_config(script_location=temp_dir))
    _assert_linear_or_empty_revision_graph(script)
    assert script.get_bases() == ["0001_first"]
    assert script.get_heads() == ["0002_second"]
    assert [rev.revision for rev in script.walk_revisions()] == [
        "0002_second",
        "0001_first",
    ]


def test_revision_graph_validation_detects_multiple_independent_heads(
    tmp_path: Path,
) -> None:
    """Multiple independent heads are explicitly detected as a graph error."""
    temp_dir = _create_isolated_alembic_dir(tmp_path)
    versions_dir = temp_dir / "versions"
    _write_temp_revision(
        versions_dir,
        revision_id="0001_branch_a",
        down_revision=None,
        table_name="temp_branch_a",
    )
    _write_temp_revision(
        versions_dir,
        revision_id="0002_branch_b",
        down_revision=None,
        table_name="temp_branch_b",
    )

    script = ScriptDirectory.from_config(_build_alembic_config(script_location=temp_dir))
    assert set(script.get_heads()) == {"0001_branch_a", "0002_branch_b"}
    with pytest.raises(AssertionError, match="Multiple migration heads"):
        _assert_linear_or_empty_revision_graph(script)


def test_temp_migration_environment_is_isolated_when_permanent_revisions_exist(
    tmp_path: Path,
) -> None:
    """Temporary environments exclude existing permanent revisions in source versions/."""
    simulated_source = _create_isolated_alembic_dir(
        tmp_path, dir_name="simulated_permanent_alembic"
    )
    _write_temp_revision(
        simulated_source / "versions",
        revision_id="perm_0001",
        down_revision=None,
        table_name="simulated_permanent_table",
    )
    source_before = _snapshot_directory(simulated_source / "versions")

    isolated_dir = _create_isolated_alembic_dir(
        tmp_path,
        source_alembic_dir=simulated_source,
        dir_name="isolated_test_alembic",
    )
    isolated_script = ScriptDirectory.from_config(
        _build_alembic_config(script_location=isolated_dir)
    )
    assert isolated_script.get_heads() == []
    assert list((isolated_dir / "versions").glob("*.py")) == []
    assert _snapshot_directory(simulated_source / "versions") == source_before


def test_base_metadata_naming_conventions_are_preserved_for_alembic() -> None:
    """Shared Base.metadata exposes PostgreSQL constraint naming conventions."""
    from app.db import models

    assert models.Base is Base
    conventions = Base.metadata.naming_convention
    for key in ("pk", "fk", "ix", "uq", "ck"):
        assert key in conventions


def test_offline_sql_generation_succeeds_on_isolated_empty_history(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline upgrade --sql uses PostgreSQL dialect without DATABASE_URL or engine."""
    temp_dir = _create_isolated_alembic_dir(tmp_path)
    cfg = _build_alembic_config(script_location=temp_dir)

    with (
        patch("app.db.migrations.get_settings") as mock_get_settings,
        patch("app.db.migrations.create_engine") as mock_create_engine,
    ):
        command.upgrade(cfg, "head", sql=True)

    mock_get_settings.assert_not_called()
    mock_create_engine.assert_not_called()
    sql_output = capsys.readouterr().out
    assert "BEGIN;" in sql_output
    assert "COMMIT;" in sql_output
    assert OFFLINE_POSTGRESQL_URL.drivername == "postgresql+psycopg"


def test_offline_upgrade_and_downgrade_sql_generation_with_temp_revision(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Isolated temp revision generates valid PostgreSQL upgrade/downgrade SQL."""
    permanent_before = _snapshot_directory(ALEMBIC_SCRIPT_DIR / "versions")
    temp_alembic_dir = _create_isolated_alembic_dir(tmp_path)
    _write_temp_revision(
        temp_alembic_dir / "versions",
        revision_id="0001_temp_probe",
        down_revision=None,
        table_name="temp_migration_probe",
    )

    upgrade_cfg = _build_alembic_config(script_location=temp_alembic_dir)
    downgrade_cfg = _build_alembic_config(script_location=temp_alembic_dir)

    with (
        patch("app.db.migrations.get_settings") as mock_get_settings,
        patch("app.db.migrations.create_engine") as mock_create_engine,
    ):
        script = ScriptDirectory.from_config(upgrade_cfg)
        assert script.get_heads() == ["0001_temp_probe"]

        command.upgrade(upgrade_cfg, "head", sql=True)
        upgrade_sql = capsys.readouterr().out

        command.downgrade(downgrade_cfg, "head:base", sql=True)
        downgrade_sql = capsys.readouterr().out

    mock_get_settings.assert_not_called()
    mock_create_engine.assert_not_called()

    assert "CREATE TABLE alembic_version" in upgrade_sql
    assert "CREATE TABLE temp_migration_probe" in upgrade_sql
    assert "CONSTRAINT pk_temp_migration_probe PRIMARY KEY" in upgrade_sql
    assert "CONSTRAINT uq_temp_migration_probe_slug UNIQUE" in upgrade_sql
    assert "INSERT INTO alembic_version" in upgrade_sql
    assert "0001_temp_probe" in upgrade_sql
    assert "BEGIN;" in upgrade_sql
    assert "COMMIT;" in upgrade_sql

    assert "DROP TABLE temp_migration_probe" in downgrade_sql
    assert "DELETE FROM alembic_version" in downgrade_sql
    assert "BEGIN;" in downgrade_sql
    assert "COMMIT;" in downgrade_sql

    assert _snapshot_directory(ALEMBIC_SCRIPT_DIR / "versions") == permanent_before


def test_migration_engine_preserves_percent_encoded_password_and_tls_with_nullpool() -> None:
    """Migration engine uses NullPool, hides params, preserves % passwords, omits readiness timeout."""
    raw_url = (
        "postgresql://fake_user:p%40ss%25w%2Ford%3A1@db.example.invalid:5432/"
        "viralflow_dev?sslmode=verify-full&sslrootcert=system&channel_binding=require"
    )
    settings = Settings(
        database_url=raw_url,
        db_connect_timeout=12,
        db_statement_timeout=3,
        db_echo=False,
        _env_file=None,
    )
    fake_engine = MagicMock()

    with patch(
        "app.db.migrations.create_engine",
        return_value=fake_engine,
    ) as mock_create_engine:
        engine = create_migration_engine(settings)

    assert engine is fake_engine
    mock_create_engine.assert_called_once()
    url_arg = mock_create_engine.call_args.args[0]
    kwargs = mock_create_engine.call_args.kwargs

    assert url_arg.drivername == "postgresql+psycopg"
    assert url_arg.password == "p@ss%w/ord:1"
    assert url_arg.query["sslmode"] == "verify-full"
    assert url_arg.query["sslrootcert"] == "system"
    assert url_arg.query["channel_binding"] == "require"
    assert kwargs["poolclass"] is NullPool
    assert kwargs["hide_parameters"] is True
    assert kwargs["echo"] is False
    assert kwargs["connect_args"] == {"connect_timeout": 12}
    assert "options" not in kwargs["connect_args"]


@pytest.mark.parametrize(
    "invalid_settings",
    [
        {"database_url": "postgresql://user:FAKE_DICT_SECRET@db.invalid:5432/app"},
        "postgresql://user:FAKE_STR_SECRET@db.invalid:5432/app",
        None,
        12345,
    ],
)
def test_online_migration_rejects_invalid_injected_settings_without_fallback(
    tmp_path: Path,
    invalid_settings: object,
) -> None:
    """Explicit invalid config.attributes['settings'] raises TypeError without fallback."""
    temp_dir = _create_isolated_alembic_dir(tmp_path)
    cfg = _build_alembic_config(script_location=temp_dir, settings=invalid_settings)

    with (
        patch("app.db.migrations.get_settings") as mock_get_settings,
        patch("app.db.migrations.create_engine") as mock_create_engine,
    ):
        with pytest.raises(TypeError) as exc_info:
            command.upgrade(cfg, "head")

    error_text = str(exc_info.value)
    assert "Settings instance" in error_text
    assert "FAKE_DICT_SECRET" not in error_text
    assert "FAKE_STR_SECRET" not in error_text
    assert "db.invalid" not in error_text
    mock_get_settings.assert_not_called()
    mock_create_engine.assert_not_called()


def test_migration_helpers_reject_non_settings_objects_without_leaking_values() -> None:
    """Direct migration helper calls reject non-Settings objects with a static TypeError."""
    bad_payload = {"secret": "FAKE_HELPER_SECRET"}
    with (
        patch("app.db.migrations.get_settings") as mock_get_settings,
        patch("app.db.migrations.create_engine") as mock_create_engine,
    ):
        with pytest.raises(TypeError) as url_exc:
            get_migration_database_url(bad_payload)  # type: ignore[arg-type]
        with pytest.raises(TypeError) as eng_exc:
            create_migration_engine("FAKE_HELPER_SECRET")  # type: ignore[arg-type]

    assert "FAKE_HELPER_SECRET" not in str(url_exc.value)
    assert "FAKE_HELPER_SECRET" not in str(eng_exc.value)
    mock_get_settings.assert_not_called()
    mock_create_engine.assert_not_called()


def test_online_migration_uses_centralized_get_settings_when_attribute_omitted(
    tmp_path: Path,
) -> None:
    """Normal CLI execution resolves centralized get_settings() when settings is omitted."""
    temp_dir = _create_isolated_alembic_dir(tmp_path)
    cfg = _build_alembic_config(script_location=temp_dir)
    assert "settings" not in cfg.attributes

    resolved_settings = Settings(
        database_url=(
            "postgresql://fakeuser:fakepass@db.example.invalid:5432/viralflow_dev"
            "?sslmode=require"
        ),
        _env_file=None,
    )
    fake_engine = MagicMock()
    fake_conn = MagicMock()
    fake_engine.connect.return_value.__enter__.return_value = fake_conn

    with (
        patch(
            "app.db.migrations.get_settings",
            return_value=resolved_settings,
        ) as mock_get_settings,
        patch("app.db.migrations.create_engine", return_value=fake_engine),
        patch("alembic.context.configure"),
        patch("alembic.context.begin_transaction"),
        patch("alembic.context.run_migrations") as mock_run,
    ):
        command.upgrade(cfg, "head")

    mock_get_settings.assert_called_once()
    mock_run.assert_called_once()
    fake_engine.connect.assert_called_once()
    fake_engine.dispose.assert_called_once()


def test_online_migration_preserves_caller_owned_injected_connection(
    tmp_path: Path,
) -> None:
    """Injected SQLAlchemy connections run migrations without creating/disposing engines."""
    temp_dir = _create_isolated_alembic_dir(tmp_path)
    caller_conn = MagicMock()
    cfg = _build_alembic_config(script_location=temp_dir, connection=caller_conn)

    with (
        patch("app.db.migrations.get_settings") as mock_get_settings,
        patch("app.db.migrations.create_engine") as mock_create_engine,
        patch("alembic.context.configure") as mock_configure,
        patch("alembic.context.begin_transaction"),
        patch("alembic.context.run_migrations") as mock_run,
    ):
        command.upgrade(cfg, "head")

    mock_get_settings.assert_not_called()
    mock_create_engine.assert_not_called()
    mock_configure.assert_called_once()
    assert mock_configure.call_args.kwargs["connection"] is caller_conn
    mock_run.assert_called_once()
    caller_conn.close.assert_not_called()


def test_online_migration_requires_configured_database_url(tmp_path: Path) -> None:
    """Online migrations reject missing DATABASE_URL with no insecure fallback."""
    empty_settings = Settings(_env_file=None)
    with pytest.raises(DatabaseNotConfiguredError):
        get_migration_database_url(empty_settings)

    temp_dir = _create_isolated_alembic_dir(tmp_path)
    cfg = _build_alembic_config(script_location=temp_dir, settings=empty_settings)
    with patch("app.db.migrations.create_engine") as mock_create_engine:
        with pytest.raises(DatabaseNotConfiguredError):
            command.upgrade(cfg, "head")
    mock_create_engine.assert_not_called()


@pytest.mark.parametrize(
    "bad_url",
    [
        "postgresql://fake_user:FAKE_MIG_SECRET@db.example.invalid:5432/appdb",
        "postgresql://fake_user:FAKE_MIG_SECRET@db.example.invalid:5432/appdb?sslmode=disable",
        "postgresql://fake_user:FAKE_MIG_SECRET@db.example.invalid:5432/appdb?sslmode=require&sslrootcert=system",
        "sqlite:///local.db",
    ],
)
def test_migration_settings_reuse_tls_and_scheme_validation_without_leaking_secrets(
    bad_url: str,
) -> None:
    """Invalid or insecure remote URLs are rejected before migration engine creation."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(database_url=bad_url, _env_file=None)

    rendered = str(exc_info.value) + repr(exc_info.value)
    assert "FAKE_MIG_SECRET" not in rendered
    assert "input_value=" not in rendered


def test_online_migration_disposes_engine_on_success(tmp_path: Path) -> None:
    """run_migrations_online disposes its NullPool engine after completing."""
    settings = Settings(
        database_url=(
            "postgresql://fakeuser:fakepass@db.example.invalid:5432/viralflow_dev"
            "?sslmode=require"
        ),
        _env_file=None,
    )
    fake_engine = MagicMock()
    fake_conn = MagicMock()
    fake_engine.connect.return_value.__enter__.return_value = fake_conn

    temp_dir = _create_isolated_alembic_dir(tmp_path)
    cfg = _build_alembic_config(script_location=temp_dir, settings=settings)
    with (
        patch("app.db.migrations.create_engine", return_value=fake_engine),
        patch("alembic.context.configure"),
        patch("alembic.context.begin_transaction"),
        patch("alembic.context.run_migrations") as mock_run,
    ):
        command.upgrade(cfg, "head")

    mock_run.assert_called_once()
    fake_engine.connect.assert_called_once()
    fake_engine.dispose.assert_called_once()


def test_online_migration_disposes_engine_even_on_connection_error(
    tmp_path: Path,
) -> None:
    """run_migrations_online always disposes its NullPool engine when connect fails."""
    settings = Settings(
        database_url=(
            "postgresql://fakeuser:fakepass@db.example.invalid:5432/viralflow_dev"
            "?sslmode=require"
        ),
        _env_file=None,
    )
    fake_engine = MagicMock()
    fake_engine.connect.side_effect = OperationalError(
        "CONNECT", {}, Exception("simulated connection failure")
    )

    temp_dir = _create_isolated_alembic_dir(tmp_path)
    cfg = _build_alembic_config(script_location=temp_dir, settings=settings)
    with patch("app.db.migrations.create_engine", return_value=fake_engine):
        with pytest.raises(OperationalError):
            command.upgrade(cfg, "head")

    fake_engine.dispose.assert_called_once()


def test_alembic_execution_does_not_import_fastapi_app() -> None:
    """Running Alembic offline never imports app.main or initializes FastAPI."""
    env = os.environ.copy()
    env.update(
        {
            "APP_ENV": "development",
            "DEBUG": "false",
            "LOG_LEVEL": "INFO",
            "DATABASE_URL": "",
        }
    )
    probe = "\n".join(
        [
            "import sys",
            "from alembic import command",
            "from alembic.config import Config",
            "cfg = Config('alembic.ini')",
            "command.upgrade(cfg, 'head', sql=True)",
            "assert 'app.main' not in sys.modules, 'app.main must not be imported by Alembic'",
            "print('OK')",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip().splitlines()[-1] == "OK"


def test_alembic_logging_preserves_application_logger_and_app_startup(
    tmp_path: Path,
) -> None:
    """Alembic fileConfig preserves the viralflow logger and does not run migrations on app startup."""
    buffer = io.StringIO()
    app_logger = configure_logging(LogLevel.INFO, stream=buffer)

    try:
        temp_dir = _create_isolated_alembic_dir(tmp_path)
        cfg = _build_alembic_config(script_location=temp_dir, configure_logger=True)
        command.upgrade(cfg, "head", sql=True)

        assert app_logger.disabled is False
        viralflow_handlers = [
            h for h in app_logger.handlers if h.get_name() == CONSOLE_HANDLER_NAME
        ]
        assert len(viralflow_handlers) == 1

        app_logger.info("still active after alembic")
        assert "still active after alembic" in buffer.getvalue()

        with TestClient(create_app(settings=Settings(_env_file=None))) as client:
            response = client.get("/health")
            assert response.status_code == 200
            assert response.json()["status"] == "healthy"
    finally:
        safe_stream = sys.__stdout__ if sys.__stdout__ is not None else sys.stdout
        configure_logging(LogLevel.INFO, stream=safe_stream)
        assert logging.getLogger(APP_LOGGER_NAME).disabled is False


INITIAL_REVISION_ID = "c6706b1eb6ae"
INITIAL_REVISION_SHA256 = (
    "d61e710e25da3e15588a3e596f5b266fc73aa5d2ff2c630c3ac47e17979f8b50"
)
AUTH_REVISION_ID = "41b22b63caf2"
AUTH_REVISION_SHA256 = (
    "63d5084f744de920797eca499bd7acd0a9496a23413350440b6e7303ccf13d34"
)
CHANNEL_REVISION_ID = "7e3c9b4d1a2f"
CHANNEL_REVISION_SHA256 = (
    "a77d3d79b6bd274ce99793435ee2f098cd2e81abb72af3e5cc0ae22ad1dec2ea"
)
JOB_QUEUE_REVISION_ID = "9f4a2c8e6b1d"
JOB_QUEUE_REVISION_SHA256 = (
    "c7fb09ec42f45425d8489bda6a69125ced5060ad20f4463bf995275e48c4720c"
)
IDEATION_REVISION_ID = "c3d8e1f4a7b2"
EXPECTED_INITIAL_TABLES = ["users", "channels", "channel_settings", "social_accounts"]
EXPECTED_AUTH_TABLES = [
    "auth_sessions",
    "auth_challenges",
    "auth_totp_credentials",
    "auth_recovery_codes",
    "auth_rate_limits",
    "audit_logs",
]
EXPECTED_JOB_QUEUE_TABLES = [
    "jobs",
    "job_attempts",
    "worker_heartbeats",
]
EXPECTED_IDEATION_TABLES = [
    "trend_sources",
    "trends",
    "trend_observations",
    "content_ideas",
    "api_usage",
]
EXPECTED_ALL_TABLES = [
    "users",
    "channels",
    "channel_settings",
    "channel_schedule_slots",
    "social_accounts",
    *EXPECTED_AUTH_TABLES,
    *EXPECTED_JOB_QUEUE_TABLES,
    *EXPECTED_IDEATION_TABLES,
]


def _load_revision_module(revision_id: str) -> tuple[Path, object]:
    """Load a permanent revision module directly from alembic/versions/."""
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI_PATH)))
    rev = script.get_revision(revision_id)
    assert rev is not None
    rev_path = Path(rev.path)
    spec = importlib.util.spec_from_file_location(f"vf_migration_{revision_id}", rev_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return rev_path, module


def test_permanent_revision_chain_structure_self_containment_and_history_immutability() -> None:
    """Linear five-revision chain preserves historical revisions byte-for-byte."""
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI_PATH)))
    _assert_linear_or_empty_revision_graph(script)

    revisions = list(script.walk_revisions())
    assert [rev.revision for rev in revisions] == [
        IDEATION_REVISION_ID,
        JOB_QUEUE_REVISION_ID,
        CHANNEL_REVISION_ID,
        AUTH_REVISION_ID,
        INITIAL_REVISION_ID,
    ]
    assert script.get_bases() == [INITIAL_REVISION_ID]
    assert script.get_heads() == [IDEATION_REVISION_ID]

    ideation_rev, job_rev, channel_rev, auth_rev, initial_rev = revisions
    assert initial_rev.down_revision is None
    assert auth_rev.down_revision == INITIAL_REVISION_ID
    assert channel_rev.down_revision == AUTH_REVISION_ID
    assert job_rev.down_revision == CHANNEL_REVISION_ID
    assert ideation_rev.down_revision == JOB_QUEUE_REVISION_ID

    # Verify all four previously committed revisions have not been modified byte-for-byte.
    assert hashlib.sha256(Path(initial_rev.path).read_bytes()).hexdigest() == INITIAL_REVISION_SHA256
    assert hashlib.sha256(Path(auth_rev.path).read_bytes()).hexdigest() == AUTH_REVISION_SHA256
    assert hashlib.sha256(Path(channel_rev.path).read_bytes()).hexdigest() == CHANNEL_REVISION_SHA256
    assert hashlib.sha256(Path(job_rev.path).read_bytes()).hexdigest() == JOB_QUEUE_REVISION_SHA256

    for rev in revisions:
        source = Path(rev.path).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("app"), (
                        f"Migration {rev.revision} must be self-contained, found import {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                assert not node.module.startswith("app"), (
                    f"Migration {rev.revision} must be self-contained, found from-import {node.module}"
                )
        assert "create_all" not in source
        assert "drop_all" not in source


def test_initial_permanent_upgrade_sql_matches_core_schema_and_order(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline upgrade to c6706b1eb6ae produces exact PostgreSQL DDL in FK order."""
    cfg = _build_alembic_config(script_location=ALEMBIC_SCRIPT_DIR)
    with (
        patch("app.db.migrations.get_settings") as mock_get_settings,
        patch("app.db.migrations.create_engine") as mock_create_engine,
    ):
        command.upgrade(cfg, INITIAL_REVISION_ID, sql=True)

    mock_get_settings.assert_not_called()
    mock_create_engine.assert_not_called()
    sql = capsys.readouterr().out

    assert "BEGIN;" in sql
    assert "COMMIT;" in sql
    assert f"INSERT INTO alembic_version (version_num) VALUES ('{INITIAL_REVISION_ID}')" in sql

    positions = [sql.index(f"CREATE TABLE {table} (") for table in EXPECTED_INITIAL_TABLES]
    assert positions == sorted(positions)

    expected_fragments = [
        "id UUID DEFAULT gen_random_uuid() NOT NULL",
        "is_active BOOLEAN DEFAULT true NOT NULL",
        "TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL",
        "CONSTRAINT pk_users PRIMARY KEY (id)",
        "CREATE UNIQUE INDEX ux_users_email_lower ON users (lower(email));",
        "status TEXT DEFAULT 'draft' NOT NULL",
        "CONSTRAINT pk_channels PRIMARY KEY (id)",
        "CONSTRAINT ck_channels_status CHECK (status IN ('draft', 'active', 'paused', 'archived'))",
        "CONSTRAINT fk_channels_owner_id_users FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE RESTRICT",
        "CONSTRAINT uq_channels_slug UNIQUE (slug)",
        "CREATE INDEX ix_channels_owner_id_status ON channels (owner_id, status);",
        "language TEXT DEFAULT 'en' NOT NULL",
        "timezone TEXT DEFAULT 'Asia/Colombo' NOT NULL",
        "categories TEXT[] NOT NULL",
        "daily_target INTEGER DEFAULT 2 NOT NULL",
        "time_windows JSONB NOT NULL",
        "retention_hours INTEGER DEFAULT 24 NOT NULL",
        "auto_publish BOOLEAN DEFAULT true NOT NULL",
        "CONSTRAINT pk_channel_settings PRIMARY KEY (channel_id)",
        "CONSTRAINT ck_channel_settings_daily_target_positive CHECK (daily_target > 0)",
        "CONSTRAINT ck_channel_settings_retention_hours_non_negative CHECK (retention_hours >= 0)",
        "CONSTRAINT ck_channel_settings_categories_non_empty CHECK (cardinality(categories) > 0)",
        "CONSTRAINT fk_channel_settings_channel_id_channels FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE RESTRICT",
        "status TEXT DEFAULT 'active' NOT NULL",
        "CONSTRAINT pk_social_accounts PRIMARY KEY (id)",
        "CONSTRAINT ck_social_accounts_platform CHECK (platform IN ('youtube', 'facebook'))",
        "CONSTRAINT ck_social_accounts_status CHECK (status IN ('active', 'disconnected', 'revoked', 'disabled'))",
        "CONSTRAINT fk_social_accounts_channel_id_channels FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE RESTRICT",
        "CONSTRAINT uq_social_accounts_platform_external_account_id UNIQUE (platform, external_account_id)",
        "CONSTRAINT uq_social_accounts_channel_id_id UNIQUE (channel_id, id)",
        "CREATE INDEX ix_social_accounts_channel_id_status ON social_accounts (channel_id, status);",
        "CREATE UNIQUE INDEX ux_social_accounts_channel_id_platform_active ON social_accounts (channel_id, platform) WHERE status = 'active';",
    ]
    for fragment in expected_fragments:
        assert fragment in sql, f"Missing expected SQL fragment: {fragment}"

    # Verify zero duplicated naming convention prefixes anywhere in generated SQL.
    for prefix in ("pk", "fk", "uq", "ck", "ix", "ux"):
        assert re.search(rf"\b{prefix}_[a-z_]+_{prefix}_", sql) is None


def test_initial_permanent_downgrade_sql_drops_in_reverse_dependency_order(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline downgrade c6706b1eb6ae:base drops core objects in reverse FK order."""
    cfg = _build_alembic_config(script_location=ALEMBIC_SCRIPT_DIR)
    with (
        patch("app.db.migrations.get_settings") as mock_get_settings,
        patch("app.db.migrations.create_engine") as mock_create_engine,
    ):
        command.downgrade(cfg, f"{INITIAL_REVISION_ID}:base", sql=True)

    mock_get_settings.assert_not_called()
    mock_create_engine.assert_not_called()
    sql = capsys.readouterr().out

    assert "BEGIN;" in sql
    assert "COMMIT;" in sql
    assert f"DELETE FROM alembic_version WHERE alembic_version.version_num = '{INITIAL_REVISION_ID}'" in sql

    ordered_drops = [
        "DROP INDEX ux_social_accounts_channel_id_platform_active;",
        "DROP INDEX ix_social_accounts_channel_id_status;",
        "DROP TABLE social_accounts;",
        "DROP TABLE channel_settings;",
        "DROP INDEX ix_channels_owner_id_status;",
        "DROP TABLE channels;",
        "DROP INDEX ux_users_email_lower;",
        "DROP TABLE users;",
    ]
    drop_positions = [sql.index(stmt) for stmt in ordered_drops]
    assert drop_positions == sorted(drop_positions)


def test_auth_migration_offline_upgrade_sql_includes_precheck_single_admin_and_six_tables(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline upgrade c6706b1eb6ae:41b22b63caf2 compiles valid PostgreSQL DDL offline."""
    cfg = _build_alembic_config(script_location=ALEMBIC_SCRIPT_DIR)
    with (
        patch("app.db.migrations.get_settings") as mock_get_settings,
        patch("app.db.migrations.create_engine") as mock_create_engine,
    ):
        command.upgrade(cfg, f"{INITIAL_REVISION_ID}:{AUTH_REVISION_ID}", sql=True)

    mock_get_settings.assert_not_called()
    mock_create_engine.assert_not_called()
    sql = capsys.readouterr().out

    assert "BEGIN;" in sql
    assert "COMMIT;" in sql
    assert (
        f"UPDATE alembic_version SET version_num='{AUTH_REVISION_ID}' "
        f"WHERE alembic_version.version_num = '{INITIAL_REVISION_ID}';"
    ) in sql
    assert "END $$;;" not in sql

    # Single-admin precheck runs before index creation and never deletes/modifies rows.
    precheck_pos = sql.index("SELECT COUNT(*) INTO user_count FROM users;")
    single_admin_idx_pos = sql.index(
        "CREATE UNIQUE INDEX ux_users_single_admin ON users ((true));"
    )
    assert precheck_pos < single_admin_idx_pos
    assert "DELETE FROM users" not in sql
    assert "UPDATE users" not in sql
    assert "USING ERRCODE = '23505'" in sql

    positions = [sql.index(f"CREATE TABLE {table} (") for table in EXPECTED_AUTH_TABLES]
    assert positions == sorted(positions)
    assert single_admin_idx_pos < positions[0]

    expected_fragments = [
        "CONSTRAINT uq_auth_sessions_token_digest UNIQUE (token_digest)",
        "CONSTRAINT ck_auth_sessions_idle_expires_at_bounds CHECK (idle_expires_at > created_at AND idle_expires_at <= absolute_expires_at)",
        "CONSTRAINT fk_auth_sessions_user_id_users FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE RESTRICT",
        "CREATE INDEX ix_auth_sessions_user_id_revoked_at_absolute_expires_at ON auth_sessions (user_id, revoked_at, absolute_expires_at);",
        "CONSTRAINT uq_auth_challenges_user_id_id UNIQUE (user_id, id)",
        "CONSTRAINT ck_auth_challenges_consumed_and_revoked_mutually_exclusive CHECK (NOT (consumed_at IS NOT NULL AND revoked_at IS NOT NULL))",
        "CONSTRAINT fk_auth_totp_credentials_enrollment_challenge FOREIGN KEY(user_id, enrollment_challenge_id) REFERENCES auth_challenges (user_id, id) ON DELETE RESTRICT",
        "CONSTRAINT ck_auth_totp_credentials_pending_requires_challenge CHECK ((status = 'pending' AND enrollment_challenge_id IS NOT NULL) OR (status <> 'pending' AND enrollment_challenge_id IS NULL))",
        "CREATE UNIQUE INDEX ux_auth_totp_credentials_user_active ON auth_totp_credentials (user_id) WHERE status = 'active';",
        "CREATE UNIQUE INDEX ux_auth_totp_credentials_user_pending ON auth_totp_credentials (user_id) WHERE status = 'pending';",
        "CREATE UNIQUE INDEX ux_auth_totp_credentials_enrollment_challenge ON auth_totp_credentials (enrollment_challenge_id) WHERE enrollment_challenge_id IS NOT NULL;",
        "CONSTRAINT uq_auth_recovery_codes_user_id_code_digest UNIQUE (user_id, code_digest)",
        "CREATE INDEX ix_auth_recovery_codes_user_id_unused ON auth_recovery_codes (user_id) WHERE used_at IS NULL AND revoked_at IS NULL;",
        "CONSTRAINT uq_auth_rate_limits_scope_bucket_key UNIQUE (scope, bucket_key)",
        "details JSONB DEFAULT '{}'::jsonb NOT NULL",
        "CONSTRAINT fk_audit_logs_actor_id_users FOREIGN KEY(actor_id) REFERENCES users (id) ON DELETE RESTRICT",
        "CONSTRAINT fk_audit_logs_channel_id_channels FOREIGN KEY(channel_id) REFERENCES channels (id) ON DELETE RESTRICT",
    ]
    for fragment in expected_fragments:
        assert fragment in sql, f"Missing expected auth SQL fragment: {fragment}"

    for prefix in ("pk", "fk", "uq", "ck", "ix", "ux"):
        assert re.search(rf"\b{prefix}_[a-z_]+_{prefix}_", sql) is None


def test_auth_migration_offline_downgrade_sql_preserves_four_core_tables(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline downgrade 41b22b63caf2:c6706b1eb6ae removes only auth/audit objects."""
    cfg = _build_alembic_config(script_location=ALEMBIC_SCRIPT_DIR)
    with (
        patch("app.db.migrations.get_settings") as mock_get_settings,
        patch("app.db.migrations.create_engine") as mock_create_engine,
    ):
        command.downgrade(cfg, f"{AUTH_REVISION_ID}:{INITIAL_REVISION_ID}", sql=True)

    mock_get_settings.assert_not_called()
    mock_create_engine.assert_not_called()
    sql = capsys.readouterr().out

    assert "BEGIN;" in sql
    assert "COMMIT;" in sql
    assert (
        f"UPDATE alembic_version SET version_num='{INITIAL_REVISION_ID}' "
        f"WHERE alembic_version.version_num = '{AUTH_REVISION_ID}';"
    ) in sql

    ordered_drops = [
        "DROP INDEX ix_audit_logs_entity_type_entity_id;",
        "DROP INDEX ix_audit_logs_actor_id_created_at;",
        "DROP INDEX ix_audit_logs_channel_id_created_at;",
        "DROP TABLE audit_logs;",
        "DROP INDEX ix_auth_rate_limits_last_attempt_at;",
        "DROP INDEX ix_auth_rate_limits_blocked_until;",
        "DROP TABLE auth_rate_limits;",
        "DROP INDEX ix_auth_recovery_codes_user_id_unused;",
        "DROP INDEX ix_auth_recovery_codes_user_id_batch_id;",
        "DROP TABLE auth_recovery_codes;",
        "DROP INDEX ix_auth_totp_credentials_user_id_status;",
        "DROP INDEX ux_auth_totp_credentials_enrollment_challenge;",
        "DROP INDEX ux_auth_totp_credentials_user_pending;",
        "DROP INDEX ux_auth_totp_credentials_user_active;",
        "DROP TABLE auth_totp_credentials;",
        "DROP INDEX ix_auth_challenges_expires_at;",
        "DROP INDEX ix_auth_challenges_user_id_expires_at;",
        "DROP TABLE auth_challenges;",
        "DROP INDEX ix_auth_sessions_idle_expires_at;",
        "DROP INDEX ix_auth_sessions_absolute_expires_at;",
        "DROP INDEX ix_auth_sessions_user_id_revoked_at_absolute_expires_at;",
        "DROP TABLE auth_sessions;",
        "DROP INDEX ux_users_single_admin;",
    ]
    drop_positions = [sql.index(stmt) for stmt in ordered_drops]
    assert drop_positions == sorted(drop_positions)

    # Confirm the four core tables and ux_users_email_lower are untouched.
    for preserved in (
        "DROP TABLE users",
        "DROP TABLE channels",
        "DROP TABLE channel_settings",
        "DROP TABLE social_accounts",
        "DROP INDEX ux_users_email_lower",
    ):
        assert preserved not in sql


def test_full_chain_head_to_base_downgrade_sql_compiles_cleanly(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline downgrade head:base tears down both revisions cleanly without DB access."""
    cfg = _build_alembic_config(script_location=ALEMBIC_SCRIPT_DIR)
    with (
        patch("app.db.migrations.get_settings") as mock_get_settings,
        patch("app.db.migrations.create_engine") as mock_create_engine,
    ):
        command.downgrade(cfg, "head:base", sql=True)

    mock_get_settings.assert_not_called()
    mock_create_engine.assert_not_called()
    sql = capsys.readouterr().out
    assert sql.index("DROP TABLE api_usage;") < sql.index("DROP TABLE content_ideas;")
    assert sql.index("DROP TABLE content_ideas;") < sql.index("DROP TABLE trend_observations;")
    assert sql.index("DROP TABLE trend_observations;") < sql.index("DROP TABLE trends;")
    assert sql.index("DROP TABLE trends;") < sql.index("DROP TABLE trend_sources;")
    assert sql.index("DROP TABLE trend_sources;") < sql.index("DROP TABLE worker_heartbeats;")
    assert sql.index("DROP TABLE worker_heartbeats;") < sql.index("DROP TABLE job_attempts;")
    assert sql.index("DROP TABLE job_attempts;") < sql.index("DROP TABLE jobs;")
    assert sql.index("DROP TABLE jobs;") < sql.index("DROP TABLE audit_logs;")
    assert sql.index("DROP TABLE audit_logs;") < sql.index("DROP TABLE auth_totp_credentials;")
    assert sql.index("DROP TABLE auth_totp_credentials;") < sql.index("DROP TABLE auth_challenges;")
    assert sql.index("DROP INDEX ux_users_single_admin;") < sql.index("DROP TABLE users;")
    assert f"DELETE FROM alembic_version WHERE alembic_version.version_num = '{INITIAL_REVISION_ID}'" in sql


def test_ideation_migration_offline_upgrade_and_downgrade_sql(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline upgrade/downgrade for c3d8e1f4a7b2 emits additive constraint, 5 tables, and guards."""
    cfg = _build_alembic_config(script_location=ALEMBIC_SCRIPT_DIR)
    with (
        patch("app.db.migrations.get_settings") as mock_get_settings,
        patch("app.db.migrations.create_engine") as mock_create_engine,
    ):
        command.upgrade(cfg, f"{JOB_QUEUE_REVISION_ID}:{IDEATION_REVISION_ID}", sql=True)
        upgrade_sql = capsys.readouterr().out
        command.downgrade(cfg, f"{IDEATION_REVISION_ID}:{JOB_QUEUE_REVISION_ID}", sql=True)
        downgrade_sql = capsys.readouterr().out

    mock_get_settings.assert_not_called()
    mock_create_engine.assert_not_called()

    assert "BEGIN;" in upgrade_sql and "COMMIT;" in upgrade_sql
    assert "END $$;;" not in upgrade_sql
    assert "ON DELETE CASCADE" not in upgrade_sql
    assert "ALTER TABLE channels ADD CONSTRAINT uq_channels_owner_id_id UNIQUE (owner_id, id);" in upgrade_sql

    positions = [upgrade_sql.index(f"CREATE TABLE {table} (") for table in EXPECTED_IDEATION_TABLES]
    assert positions == sorted(positions)

    for fragment in (
        "CONSTRAINT uq_trend_sources_id_source_type UNIQUE (id, source_type)",
        "CONSTRAINT ck_trend_sources_youtube_policy",
        "CONSTRAINT fk_trends_source_id_source_type FOREIGN KEY(source_id, source_type) REFERENCES trend_sources (id, source_type) ON DELETE RESTRICT",
        "CONSTRAINT fk_trends_owner_channel FOREIGN KEY(owner_id, channel_id) REFERENCES channels (owner_id, id) ON DELETE RESTRICT",
        "CONSTRAINT uq_trends_id_derived_eligible UNIQUE (id, derived_scoring_permitted)",
        "CONSTRAINT ck_trends_manual_evidence_scope",
        "CONSTRAINT fk_trend_observations_trend_derived_eligible FOREIGN KEY(trend_id, derived_scoring_permitted) REFERENCES trends (id, derived_scoring_permitted) ON DELETE RESTRICT",
        "CONSTRAINT uq_content_ideas_channel_id_id UNIQUE (channel_id, id)",
        "CONSTRAINT fk_content_ideas_channel_source_job FOREIGN KEY(channel_id, source_job_id) REFERENCES jobs (channel_id, id) ON DELETE RESTRICT",
        "CONSTRAINT fk_content_ideas_channel_retried_from FOREIGN KEY(channel_id, retried_from_idea_id) REFERENCES content_ideas (channel_id, id) ON DELETE RESTRICT",
        "niche_slug ~ '^[a-z0-9]+(_[a-z0-9]+)*$'",
        "CONSTRAINT ck_content_ideas_ready_requires_safety CHECK (editorial_status <> 'ready' OR safety_status = 'passed')",
        "CONSTRAINT uq_api_usage_scope_metric_request_key UNIQUE (provider, model_id, quota_scope, metric, request_key)",
        "CONSTRAINT ck_api_usage_non_dispatched_forbids_marker",
        "CREATE INDEX ix_api_usage_rolling_dispatched ON api_usage (provider, model_id, quota_scope, metric, dispatched_at) WHERE dispatched_at IS NOT NULL;",
    ):
        assert fragment in upgrade_sql, f"Missing expected VF-048 SQL fragment: {fragment}"

    for prefix in ("pk", "fk", "uq", "ck", "ix", "ux"):
        assert re.search(rf"\b{prefix}_[a-z_]+_{prefix}_", upgrade_sql) is None

    ordered_guard_steps = [
        "BEGIN;",
        "IF current_isolation <> 'read committed' THEN",
        "PERFORM pg_catalog.set_config('lock_timeout', '5000ms', true);",
        "LOCK TABLE trend_sources, trends, trend_observations, content_ideas, api_usage",
        "SELECT COUNT(*) INTO blocking_count FROM api_usage;",
        "SELECT COUNT(*) INTO blocking_count FROM content_ideas;",
        "SELECT COUNT(*) INTO blocking_count FROM trend_observations;",
        "SELECT COUNT(*) INTO blocking_count FROM trends;",
        "SELECT COUNT(*) INTO blocking_count FROM trend_sources;",
        "DROP TABLE api_usage;",
        "DROP TABLE content_ideas;",
        "DROP TABLE trend_observations;",
        "DROP TABLE trends;",
        "DROP TABLE trend_sources;",
        "ALTER TABLE channels DROP CONSTRAINT uq_channels_owner_id_id;",
        "COMMIT;",
    ]
    guard_positions = [downgrade_sql.index(step) for step in ordered_guard_steps]
    assert guard_positions == sorted(guard_positions)
    for preserved in ("DROP TABLE jobs", "DROP TABLE channels", "DROP TABLE users", "DROP TABLE audit_logs"):
        assert preserved not in downgrade_sql


def test_job_queue_migration_offline_upgrade_and_downgrade_sql(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline upgrade/downgrade for 9f4a2c8e6b1d emits additive tables, constraints, and guards."""
    cfg = _build_alembic_config(script_location=ALEMBIC_SCRIPT_DIR)
    with (
        patch("app.db.migrations.get_settings") as mock_get_settings,
        patch("app.db.migrations.create_engine") as mock_create_engine,
    ):
        command.upgrade(cfg, f"{CHANNEL_REVISION_ID}:{JOB_QUEUE_REVISION_ID}", sql=True)
        upgrade_sql = capsys.readouterr().out
        command.downgrade(cfg, f"{JOB_QUEUE_REVISION_ID}:{CHANNEL_REVISION_ID}", sql=True)
        downgrade_sql = capsys.readouterr().out

    mock_get_settings.assert_not_called()
    mock_create_engine.assert_not_called()

    assert "BEGIN;" in upgrade_sql and "COMMIT;" in upgrade_sql
    assert "END $$;;" not in upgrade_sql
    assert "ALTER TABLE" not in upgrade_sql
    assert "ON DELETE CASCADE" not in upgrade_sql

    positions = [upgrade_sql.index(f"CREATE TABLE {table} (") for table in EXPECTED_JOB_QUEUE_TABLES]
    assert positions == sorted(positions)

    for fragment in (
        "CONSTRAINT uq_jobs_channel_id_id UNIQUE (channel_id, id)",
        "CONSTRAINT uq_jobs_channel_id_idempotency_key UNIQUE (channel_id, idempotency_key)",
        "CONSTRAINT fk_jobs_channel_retried_from FOREIGN KEY(channel_id, retried_from_job_id) REFERENCES jobs (channel_id, id) ON DELETE RESTRICT",
        "CONSTRAINT ck_jobs_no_self_retry CHECK (retried_from_job_id IS NULL OR retried_from_job_id <> id)",
        "octet_length(input_payload::text) <= 24576",
        "octet_length(result_payload::text) <= 49152",
        "CREATE INDEX ix_jobs_claimable ON jobs (priority DESC, scheduled_for, created_at, id) WHERE status IN ('queued', 'retry_scheduled');",
        "CREATE INDEX ix_jobs_running_lease_expires ON jobs (lease_expires_at) WHERE status IN ('running', 'cancel_requested');",
        "CREATE INDEX ix_jobs_channel_active ON jobs (channel_id) WHERE status IN ('running', 'cancel_requested');",
        "CREATE INDEX ix_jobs_channel_status_created ON jobs (channel_id, status, created_at DESC);",
        "CREATE INDEX ix_jobs_status_type_created ON jobs (status, job_type, created_at DESC);",
        "CREATE INDEX ix_jobs_retried_from_job_id ON jobs (retried_from_job_id) WHERE retried_from_job_id IS NOT NULL;",
        "CREATE INDEX ix_jobs_terminal_completed_at ON jobs (completed_at) WHERE status IN ('completed', 'failed', 'cancelled');",
        "CONSTRAINT fk_job_attempts_channel_job FOREIGN KEY(channel_id, job_id) REFERENCES jobs (channel_id, id) ON DELETE RESTRICT",
        "CREATE UNIQUE INDEX ux_job_attempts_one_running_per_job ON job_attempts (job_id) WHERE status = 'running';",
        "CREATE INDEX ix_job_attempts_job_id_started_at ON job_attempts (job_id, started_at);",
        "CONSTRAINT fk_worker_heartbeats_current_job_id_jobs FOREIGN KEY(current_job_id) REFERENCES jobs (id) ON DELETE SET NULL",
        "CREATE INDEX ix_worker_heartbeats_last_heartbeat ON worker_heartbeats (last_heartbeat_at DESC);",
    ):
        assert fragment in upgrade_sql, f"Missing expected VF-038 SQL fragment: {fragment}"

    for prefix in ("pk", "fk", "uq", "ck", "ix", "ux"):
        assert re.search(rf"\b{prefix}_[a-z_]+_{prefix}_", upgrade_sql) is None

    assert "Refusing downgrade to 7e3c9b4d1a2f" in downgrade_sql
    assert "pg_catalog.current_setting('transaction_isolation')" in downgrade_sql
    assert "USING ERRCODE = '25001'" in downgrade_sql
    assert "pg_catalog.set_config('lock_timeout', '5000ms', true)" in downgrade_sql
    assert "LOCK TABLE jobs, job_attempts, worker_heartbeats IN ACCESS EXCLUSIVE MODE;" in downgrade_sql
    assert "SELECT COUNT(*) INTO blocking_count FROM job_attempts;" in downgrade_sql
    assert "SELECT COUNT(*) INTO blocking_count FROM jobs;" in downgrade_sql
    assert "SELECT COUNT(*) INTO blocking_count FROM worker_heartbeats;" in downgrade_sql
    assert "USING ERRCODE = '22023'" in downgrade_sql
    assert "END $$;;" not in downgrade_sql

    # Verify strict transactional ordering inside downgrade SQL:
    # BEGIN -> isolation guard -> bounded lock_timeout -> ACCESS EXCLUSIVE LOCK TABLE ->
    # empty-table COUNT(*) checks -> DROP INDEX / DROP TABLE -> COMMIT.
    ordered_guard_steps = [
        "BEGIN;",
        "IF current_isolation <> 'read committed' THEN",
        "PERFORM pg_catalog.set_config('lock_timeout', '5000ms', true);",
        "LOCK TABLE jobs, job_attempts, worker_heartbeats IN ACCESS EXCLUSIVE MODE;",
        "SELECT COUNT(*) INTO blocking_count FROM job_attempts;",
        "SELECT COUNT(*) INTO blocking_count FROM jobs;",
        "SELECT COUNT(*) INTO blocking_count FROM worker_heartbeats;",
        "DROP TABLE worker_heartbeats;",
        "DROP TABLE job_attempts;",
        "DROP TABLE jobs;",
        "COMMIT;",
    ]
    guard_positions = [downgrade_sql.index(step) for step in ordered_guard_steps]
    assert guard_positions == sorted(guard_positions)

    ordered_drops = [
        "DROP INDEX ix_worker_heartbeats_last_heartbeat;",
        "DROP TABLE worker_heartbeats;",
        "DROP INDEX ix_job_attempts_job_id_started_at;",
        "DROP INDEX ux_job_attempts_one_running_per_job;",
        "DROP TABLE job_attempts;",
        "DROP INDEX ix_jobs_terminal_completed_at;",
        "DROP INDEX ix_jobs_retried_from_job_id;",
        "DROP INDEX ix_jobs_status_type_created;",
        "DROP INDEX ix_jobs_channel_status_created;",
        "DROP INDEX ix_jobs_channel_active;",
        "DROP INDEX ix_jobs_running_lease_expires;",
        "DROP INDEX ix_jobs_claimable;",
        "DROP TABLE jobs;",
    ]
    drop_positions = [downgrade_sql.index(stmt) for stmt in ordered_drops]
    assert drop_positions == sorted(drop_positions)
    for preserved in ("DROP TABLE channels", "DROP TABLE users", "DROP TABLE audit_logs"):
        assert preserved not in downgrade_sql


def test_channel_migration_offline_upgrade_and_downgrade_sql(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline upgrade/downgrade for 7e3c9b4d1a2f emits preflight, safe defaults, and safeguards."""
    cfg = _build_alembic_config(script_location=ALEMBIC_SCRIPT_DIR)
    with (
        patch("app.db.migrations.get_settings") as mock_get_settings,
        patch("app.db.migrations.create_engine") as mock_create_engine,
    ):
        command.upgrade(cfg, f"{AUTH_REVISION_ID}:{CHANNEL_REVISION_ID}", sql=True)
        upgrade_sql = capsys.readouterr().out
        command.downgrade(cfg, f"{CHANNEL_REVISION_ID}:{AUTH_REVISION_ID}", sql=True)
        downgrade_sql = capsys.readouterr().out

    mock_get_settings.assert_not_called()
    mock_create_engine.assert_not_called()

    assert "BEGIN;" in upgrade_sql and "COMMIT;" in upgrade_sql
    assert "END $$;;" not in upgrade_sql
    assert "ux_channels_slug_lower" in upgrade_sql
    assert "SET activated_at = created_at" in upgrade_sql
    assert "ck_channels_active_requires_activated_at" in upgrade_sql
    assert "ALTER TABLE channel_settings ALTER COLUMN auto_publish SET DEFAULT false;" in upgrade_sql
    assert "UPDATE channel_settings SET daily_generation_limit = daily_target" in upgrade_sql
    assert "CREATE TABLE channel_schedule_slots (" in upgrade_sql
    assert "CREATE UNIQUE INDEX ux_social_accounts_platform_external_account_id" in upgrade_sql
    assert "DELETE FROM channels" not in upgrade_sql
    assert "DELETE FROM channel_settings" not in upgrade_sql

    assert "Refusing downgrade to 41b22b63caf2" in downgrade_sql
    assert "content_preferences <> '{}'::jsonb" in downgrade_sql
    assert "media_preferences <> '{}'::jsonb" in downgrade_sql
    assert "platform_config <> '{}'::jsonb" in downgrade_sql
    assert "daily_publish_limit <> 2" in downgrade_sql
    assert "activated_at IS NOT NULL" in downgrade_sql
    assert "DROP TABLE channel_schedule_slots;" in downgrade_sql
    assert "ALTER TABLE channel_settings ALTER COLUMN auto_publish SET DEFAULT true;" in downgrade_sql


def test_full_migration_chain_schema_matches_orm_metadata_across_all_nineteen_tables() -> None:
    """Replaying all 5 revisions onto MetaData matches Base.metadata across 19 tables."""
    assert db_models.Base is Base
    _, initial_mod = _load_revision_module(INITIAL_REVISION_ID)
    _, auth_mod = _load_revision_module(AUTH_REVISION_ID)
    _, channel_mod = _load_revision_module(CHANNEL_REVISION_ID)
    _, job_queue_mod = _load_revision_module(JOB_QUEUE_REVISION_ID)
    _, ideation_mod = _load_revision_module(IDEATION_REVISION_ID)

    migrated_meta = sa.MetaData()
    created_tables: list[str] = []
    executed_sql: list[str] = []
    recorded_indexes: dict[str, dict[str, tuple[bool, str | None]]] = {
        name: {} for name in EXPECTED_ALL_TABLES
    }

    class _RecorderOp:
        @staticmethod
        def f(name: str) -> str:
            return name

        @staticmethod
        def execute(sql_text: str) -> None:
            executed_sql.append(str(sql_text))

        @staticmethod
        def create_table(table_name: str, *items: object) -> sa.Table:
            created_tables.append(table_name)
            return sa.Table(table_name, migrated_meta, *items)

        @staticmethod
        def add_column(table_name: str, column: sa.Column[object]) -> None:
            migrated_meta.tables[table_name].append_column(column)

        @staticmethod
        def alter_column(
            table_name: str,
            column_name: str,
            *,
            nullable: bool | None = None,
            server_default: object = ...,
            **_kw: object,
        ) -> None:
            col = migrated_meta.tables[table_name].c[column_name]
            if nullable is not None:
                col.nullable = nullable
            if server_default is not ...:
                col.server_default = (
                    sa.DefaultClause(server_default) if server_default is not None else None
                )

        @staticmethod
        def create_check_constraint(name: str, table_name: str, condition: str) -> None:
            migrated_meta.tables[table_name].append_constraint(
                sa.CheckConstraint(condition, name=name)
            )

        @staticmethod
        def create_unique_constraint(
            name: str, table_name: str, columns: list[str]
        ) -> None:
            migrated_meta.tables[table_name].append_constraint(
                sa.UniqueConstraint(*columns, name=name)
            )

        @staticmethod
        def drop_constraint(name: str, table_name: str, **_kw: object) -> None:
            table = migrated_meta.tables[table_name]
            to_drop = [c for c in table.constraints if c.name == name]
            assert len(to_drop) == 1, f"Constraint {name} not found on {table_name}"
            table.constraints.remove(to_drop[0])

        @staticmethod
        def create_index(
            index_name: str,
            table_name: str,
            columns: list[object],
            *,
            unique: bool = False,
            **kw: object,
        ) -> sa.Index:
            table = migrated_meta.tables[table_name]
            resolved = [
                table.c[col] if isinstance(col, str) else col for col in columns
            ]
            where_clause = kw.get("postgresql_where")
            recorded_indexes[table_name][index_name] = (
                unique,
                str(where_clause) if where_clause is not None else None,
            )
            return sa.Index(index_name, *resolved, unique=unique, **kw)

    with patch.object(initial_mod, "op", _RecorderOp):
        initial_mod.upgrade()  # type: ignore[attr-defined]
    with patch.object(auth_mod, "op", _RecorderOp):
        auth_mod.upgrade()  # type: ignore[attr-defined]
    with patch.object(channel_mod, "op", _RecorderOp):
        channel_mod.upgrade()  # type: ignore[attr-defined]
    with patch.object(job_queue_mod, "op", _RecorderOp):
        job_queue_mod.upgrade()  # type: ignore[attr-defined]
    with patch.object(ideation_mod, "op", _RecorderOp):
        ideation_mod.upgrade()  # type: ignore[attr-defined]

    assert set(migrated_meta.tables.keys()) == set(EXPECTED_ALL_TABLES)
    assert set(Base.metadata.tables.keys()) == set(EXPECTED_ALL_TABLES)

    dialect = postgresql.dialect()
    total_columns = 0
    total_constraints = 0
    total_indexes = 0

    for table_name in EXPECTED_ALL_TABLES:
        mig_table = migrated_meta.tables[table_name]
        orm_table = Base.metadata.tables[table_name]

        assert list(mig_table.columns.keys()) == list(orm_table.columns.keys())
        total_columns += len(mig_table.columns)

        for col_name in orm_table.columns.keys():
            mig_col = mig_table.c[col_name]
            orm_col = orm_table.c[col_name]
            assert mig_col.nullable == orm_col.nullable
            assert mig_col.type.compile(dialect=dialect) == orm_col.type.compile(
                dialect=dialect
            )
            mig_default = (
                str(mig_col.server_default.arg) if mig_col.server_default is not None else None
            )
            orm_default = (
                str(orm_col.server_default.arg) if orm_col.server_default is not None else None
            )
            assert mig_default == orm_default

        mig_constraints = {
            c.name: type(c).__name__
            for c in mig_table.constraints
            if isinstance(
                c,
                (
                    sa.PrimaryKeyConstraint,
                    sa.ForeignKeyConstraint,
                    sa.UniqueConstraint,
                    sa.CheckConstraint,
                ),
            )
        }
        orm_constraints = {
            c.name: type(c).__name__
            for c in orm_table.constraints
            if isinstance(
                c,
                (
                    sa.PrimaryKeyConstraint,
                    sa.ForeignKeyConstraint,
                    sa.UniqueConstraint,
                    sa.CheckConstraint,
                ),
            )
        }
        assert mig_constraints == orm_constraints
        total_constraints += len(mig_constraints)

        mig_fks = {
            (fk.column.table.name, fk.column.name, fk.ondelete)
            for fk in mig_table.foreign_keys
        }
        orm_fks = {
            (fk.column.table.name, fk.column.name, fk.ondelete)
            for fk in orm_table.foreign_keys
        }
        assert mig_fks == orm_fks

        mig_indexes = recorded_indexes[table_name]
        orm_indexes = {
            idx.name: (
                idx.unique,
                str(idx.dialect_options["postgresql"]["where"])
                if idx.dialect_options["postgresql"].get("where") is not None
                else None,
            )
            for idx in orm_table.indexes
        }
        assert mig_indexes == orm_indexes
        total_indexes += len(mig_indexes)

    assert total_columns == 304
    assert total_constraints == 246
    assert total_indexes == 53
