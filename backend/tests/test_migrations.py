"""Offline behavioral tests for the ViralFlow Alembic migration framework."""

import io
import logging
import os
from pathlib import Path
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
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from app.core.config import BACKEND_DIR, LogLevel, Settings
from app.core.logging import APP_LOGGER_NAME, CONSOLE_HANDLER_NAME, configure_logging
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


def _build_alembic_config(
    *,
    script_location: Path = ALEMBIC_SCRIPT_DIR,
    output_buffer: io.StringIO | None = None,
    settings: Settings | None = None,
    configure_logger: bool = False,
) -> Config:
    """Create an Alembic Config pointing at the requested script directory."""
    cfg = Config(str(ALEMBIC_INI_PATH), stdout=output_buffer)
    cfg.set_main_option("script_location", str(script_location))
    cfg.attributes["configure_logger"] = configure_logger
    if settings is not None:
        cfg.attributes["settings"] = settings
    return cfg


def test_alembic_config_has_no_hardcoded_url_and_discovers_script_directory() -> None:
    """alembic.ini omits sqlalchemy.url and resolves backend/alembic cleanly."""
    cfg = Config(str(ALEMBIC_INI_PATH))
    assert cfg.get_main_option("sqlalchemy.url") is None

    script = ScriptDirectory.from_config(cfg)
    assert Path(script.dir).resolve() == ALEMBIC_SCRIPT_DIR.resolve()
    assert (ALEMBIC_SCRIPT_DIR / "versions").is_dir()


def test_permanent_revision_graph_is_consistent_and_has_no_branches() -> None:
    """Permanent repository migration history is linear/empty without branch conflicts."""
    cfg = Config(str(ALEMBIC_INI_PATH))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    revisions = list(script.walk_revisions())
    assert len(heads) <= 1
    assert len(revisions) == 0


def test_base_metadata_naming_conventions_are_preserved_for_alembic() -> None:
    """Shared Base.metadata exposes PostgreSQL constraint naming conventions."""
    from app.db import models

    assert models.Base is Base
    conventions = Base.metadata.naming_convention
    for key in ("pk", "fk", "ix", "uq", "ck"):
        assert key in conventions


def test_offline_sql_generation_succeeds_on_empty_history_without_db_connection(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline upgrade --sql uses PostgreSQL dialect without DATABASE_URL or engine."""
    cfg = _build_alembic_config()

    with patch("app.db.migrations.create_engine") as mock_create_engine:
        command.upgrade(cfg, "head", sql=True)

    mock_create_engine.assert_not_called()
    sql_output = capsys.readouterr().out
    assert "BEGIN;" in sql_output
    assert "COMMIT;" in sql_output
    assert OFFLINE_POSTGRESQL_URL.drivername == "postgresql+psycopg"


def test_offline_upgrade_and_downgrade_sql_generation_with_temp_revision(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Temporary isolated revision generates valid PostgreSQL upgrade & downgrade SQL."""
    temp_alembic_dir = tmp_path / "alembic"
    shutil.copytree(ALEMBIC_SCRIPT_DIR, temp_alembic_dir)
    versions_dir = temp_alembic_dir / "versions"

    revision_file = versions_dir / "0001_temp_probe_table.py"
    revision_file.write_text(
        '"""Temporary test revision for offline SQL verification.\n\n'
        "Revision ID: 0001_temp_probe\n"
        "Revises:\n"
        "Create Date: 2026-01-01 00:00:00\n"
        '"""\n\n'
        "from typing import Sequence, Union\n\n"
        "from alembic import op\n"
        "import sqlalchemy as sa\n\n"
        'revision: str = "0001_temp_probe"\n'
        "down_revision: Union[str, Sequence[str], None] = None\n"
        "branch_labels: Union[str, Sequence[str], None] = None\n"
        "depends_on: Union[str, Sequence[str], None] = None\n\n\n"
        "def upgrade() -> None:\n"
        '    op.create_table(\n'
        '        "temp_migration_probe",\n'
        '        sa.Column("id", sa.Integer(), primary_key=True),\n'
        '        sa.Column("slug", sa.String(length=64), nullable=False, unique=True),\n'
        "    )\n\n\n"
        "def downgrade() -> None:\n"
        '    op.drop_table("temp_migration_probe")\n',
        encoding="utf-8",
    )

    upgrade_cfg = _build_alembic_config(script_location=temp_alembic_dir)
    downgrade_cfg = _build_alembic_config(script_location=temp_alembic_dir)

    with patch("app.db.migrations.create_engine") as mock_create_engine:
        script = ScriptDirectory.from_config(upgrade_cfg)
        assert script.get_heads() == ["0001_temp_probe"]

        command.upgrade(upgrade_cfg, "head", sql=True)
        upgrade_sql = capsys.readouterr().out

        command.downgrade(downgrade_cfg, "head:base", sql=True)
        downgrade_sql = capsys.readouterr().out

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

    # Permanent versions directory must remain untouched
    permanent_py = list((ALEMBIC_SCRIPT_DIR / "versions").glob("*.py"))
    assert permanent_py == []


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


def test_online_migration_requires_configured_database_url() -> None:
    """Online migrations reject missing DATABASE_URL with no insecure fallback."""
    empty_settings = Settings(_env_file=None)
    with pytest.raises(DatabaseNotConfiguredError):
        get_migration_database_url(empty_settings)

    cfg = _build_alembic_config(settings=empty_settings)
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


def test_online_migration_disposes_engine_on_success() -> None:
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

    cfg = _build_alembic_config(settings=settings)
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


def test_online_migration_disposes_engine_even_on_connection_error() -> None:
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

    cfg = _build_alembic_config(settings=settings)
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
            "import io, sys",
            "from alembic import command",
            "from alembic.config import Config",
            "buf = io.StringIO()",
            "cfg = Config('alembic.ini', stdout=buf)",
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


def test_alembic_logging_preserves_application_logger_and_app_startup() -> None:
    """Alembic fileConfig preserves the viralflow logger and does not run migrations on app startup."""
    buffer = io.StringIO()
    app_logger = configure_logging(LogLevel.INFO, stream=buffer)

    try:
        alembic_out = io.StringIO()
        cfg = _build_alembic_config(output_buffer=alembic_out, configure_logger=True)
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
