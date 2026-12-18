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
