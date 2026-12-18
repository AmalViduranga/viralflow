"""Secure interactive CLI for ViralFlow single-administrator bootstrap and reset.

Commands:
    python -m app.cli.auth bootstrap-admin
    python -m app.cli.auth reset-password

Security invariants:
- Never accepts passwords via CLI flags or environment variables.
- Requires interactive hidden password entry via ``getpass`` on a TTY and fails
  closed if hidden entry would fall back to echoing plaintext.
- Never prints or logs passwords, password hashes, or raw database URLs/errors.
- Disposes SQLAlchemy engines and closes sessions cleanly in ``finally``.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import getpass
import sys
from typing import TextIO
import warnings

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.auth.admin_service import (
    AdminAlreadyExistsError,
    AdminNotFoundError,
    bootstrap_admin,
    reset_admin_password,
)
from app.auth.passwords import PasswordHashingError, PasswordHashingService
from app.auth.validation import (
    AuthValidationError,
    normalize_and_validate_email,
    validate_password,
    validate_password_confirmation,
)
from app.core.config import Settings, get_settings
from app.db.session import DatabaseManager

_DISALLOWED_PASSWORD_FLAGS: frozenset[str] = frozenset(
    {
        "-p",
        "--password",
        "--passwd",
        "--pass",
        "--password-confirm",
        "--confirm-password",
        "--new-password",
        "--secret",
    }
)


class HiddenInputUnavailableError(RuntimeError):
    """Raised when secure non-echoing password entry is unavailable."""


class _AuthArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass writing cleanly to injected streams without exiting."""

    def __init__(
        self,
        *args: object,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
        **kwargs: object,
    ) -> None:
        self._stdout = stdout if stdout is not None else sys.stdout
        self._stderr = stderr if stderr is not None else sys.stderr
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    def _print_message(self, message: str, file: TextIO | None = None) -> None:
        target = self._stdout if file is sys.stdout else self._stderr
        if message:
            target.write(message)

    def error(self, message: str) -> None:
        """Report argument errors using static text so supplied values are never echoed."""
        del message
        self._stderr.write(
            "Invalid CLI arguments. Usage: python -m app.cli.auth "
            "{bootstrap-admin|reset-password}. Do not pass credentials on the "
            "command line; use interactive hidden prompts.\n"
        )
        raise SystemExit(2)


def _contains_password_cli_argument(argv: Sequence[str]) -> bool:
    """Detect disallowed password flags (including --flag=value forms)."""
    for arg in argv:
        lowered = arg.lower()
        flag_name = lowered.split("=", 1)[0]
        if flag_name in _DISALLOWED_PASSWORD_FLAGS:
            return True
        if flag_name.startswith("--") and "password" in flag_name:
            return True
    return False


def _build_parser(*, stdout: TextIO, stderr: TextIO) -> argparse.ArgumentParser:
    """Create the CLI argument parser with zero credential flags."""
    parser = _AuthArgumentParser(
        prog="python -m app.cli.auth",
        description="ViralFlow private administrator authentication CLI.",
        add_help=True,
        stdout=stdout,
        stderr=stderr,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser(
        "bootstrap-admin",
        help="Interactively bootstrap the single private administrator account.",
        stdout=stdout,
        stderr=stderr,
    )
    subparsers.add_parser(
        "reset-password",
        help=(
            "Interactively reset the administrator password, revoke all active "
            "sessions and open challenges, and preserve MFA."
        ),
        stdout=stdout,
        stderr=stderr,
    )
    return parser


def _default_stdin_isatty() -> bool:
    """Return True only when standard input is an interactive terminal."""
    return bool(sys.stdin is not None and sys.stdin.isatty())


def _prompt_hidden_password(
    prompt: str,
    *,
    getpass_fn: Callable[[str], str],
    stdin_isatty_fn: Callable[[], bool],
) -> str:
    """Read a password without terminal echo, failing closed if echo cannot be suppressed."""
    if not stdin_isatty_fn():
        raise HiddenInputUnavailableError(
            "Secure hidden password entry requires an interactive terminal (TTY)."
        )
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass_fn(prompt)
    except getpass.GetPassWarning:
        raise HiddenInputUnavailableError(
            "Secure hidden password entry is unavailable in this terminal."
        ) from None
    except (OSError, EOFError):
        raise HiddenInputUnavailableError(
            "Unable to read hidden password input from the terminal."
        ) from None


def _prompt_confirmed_password(
    *,
    prompt: str,
    confirm_prompt: str,
    getpass_fn: Callable[[str], str],
    stdin_isatty_fn: Callable[[], bool],
) -> str:
    """Prompt twice with hidden input and verify exact match without transforming input."""
    password = _prompt_hidden_password(
        prompt,
        getpass_fn=getpass_fn,
        stdin_isatty_fn=stdin_isatty_fn,
    )
    confirmation = _prompt_hidden_password(
        confirm_prompt,
        getpass_fn=getpass_fn,
        stdin_isatty_fn=stdin_isatty_fn,
    )
    validate_password_confirmation(password, confirmation)
    return password


def _resolve_settings(
    settings: Settings | None,
    *,
    stderr: TextIO,
) -> Settings | None:
    """Load and validate application settings with sanitized failure reporting."""
    try:
        return settings if settings is not None else get_settings()
    except ValidationError:
        print(
            "Authentication CLI failed: invalid configuration. "
            "Verify DATABASE_URL, DB_*, and ARGON2_* settings.",
            file=stderr,
        )
        return None


def _handle_bootstrap_admin(
    resolved_settings: Settings,
    *,
    input_fn: Callable[[str], str],
    getpass_fn: Callable[[str], str],
    stdin_isatty_fn: Callable[[], bool],
    db_manager_factory: Callable[[Settings], DatabaseManager],
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    """Execute the interactive single-administrator bootstrap workflow."""
    manager = db_manager_factory(resolved_settings)
    try:
        if not manager.is_configured:
            print(
                "Administrator bootstrap aborted: DATABASE_URL is not configured.",
                file=stderr,
            )
            return 1

        try:
            raw_email = input_fn("Administrator email: ")
        except (EOFError, OSError):
            print(
                "Administrator bootstrap aborted: unable to read email input.",
                file=stderr,
            )
            return 1
        except KeyboardInterrupt:
            print("Administrator bootstrap cancelled.", file=stderr)
            return 1

        try:
            normalized_email = normalize_and_validate_email(raw_email)
            password = _prompt_confirmed_password(
                prompt="Administrator password: ",
                confirm_prompt="Confirm administrator password: ",
                getpass_fn=getpass_fn,
                stdin_isatty_fn=stdin_isatty_fn,
            )
            validate_password(password, email=normalized_email)
            hasher = PasswordHashingService.from_settings(resolved_settings)
        except KeyboardInterrupt:
            print("Administrator bootstrap cancelled.", file=stderr)
            return 1
        except (AuthValidationError, HiddenInputUnavailableError) as exc:
            print(f"Administrator bootstrap failed: {exc}", file=stderr)
            return 1
        except ValueError:
            print(
                "Administrator bootstrap failed: invalid configuration or input.",
                file=stderr,
            )
            return 1

        try:
            with manager.session_scope() as session:
                result = bootstrap_admin(
                    session,
                    email=normalized_email,
                    password=password,
                    password_hasher=hasher,
                )
        except AdminAlreadyExistsError as exc:
            print(f"Administrator bootstrap refused: {exc}", file=stderr)
            return 1
        except (AuthValidationError, PasswordHashingError) as exc:
            print(f"Administrator bootstrap failed: {exc}", file=stderr)
            return 1
        except SQLAlchemyError as exc:
            print(
                f"Administrator bootstrap failed ({type(exc).__name__}). "
                "Verify database connectivity, TLS settings, and applied migrations.",
                file=stderr,
            )
            return 1
    finally:
        manager.dispose()

    print(
        f"Administrator account bootstrapped for {result.email} "
        "(mandatory TOTP MFA enrollment will be required on first web login).",
        file=stdout,
    )
    return 0


def _handle_reset_password(
    resolved_settings: Settings,
    *,
    getpass_fn: Callable[[str], str],
    stdin_isatty_fn: Callable[[], bool],
    db_manager_factory: Callable[[Settings], DatabaseManager],
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    """Execute the interactive CLI administrator password reset workflow."""
    manager = db_manager_factory(resolved_settings)
    try:
        if not manager.is_configured:
            print(
                "Administrator password reset aborted: DATABASE_URL is not configured.",
                file=stderr,
            )
            return 1

        try:
            new_password = _prompt_confirmed_password(
                prompt="New administrator password: ",
                confirm_prompt="Confirm new administrator password: ",
                getpass_fn=getpass_fn,
                stdin_isatty_fn=stdin_isatty_fn,
            )
            validate_password(new_password)
            hasher = PasswordHashingService.from_settings(resolved_settings)
        except KeyboardInterrupt:
            print("Administrator password reset cancelled.", file=stderr)
            return 1
        except (AuthValidationError, HiddenInputUnavailableError) as exc:
            print(f"Administrator password reset failed: {exc}", file=stderr)
            return 1
        except ValueError:
            print(
                "Administrator password reset failed: invalid configuration or input.",
                file=stderr,
            )
            return 1

        try:
            with manager.session_scope() as session:
                result = reset_admin_password(
                    session,
                    new_password=new_password,
                    password_hasher=hasher,
                )
        except AdminNotFoundError as exc:
            print(f"Administrator password reset refused: {exc}", file=stderr)
            return 1
        except (AuthValidationError, PasswordHashingError) as exc:
            print(f"Administrator password reset failed: {exc}", file=stderr)
            return 1
        except SQLAlchemyError as exc:
            print(
                f"Administrator password reset failed ({type(exc).__name__}). "
                "Verify database connectivity, TLS settings, and applied migrations.",
                file=stderr,
            )
            return 1
    finally:
        manager.dispose()

    print(
        f"Administrator password reset succeeded for {result.email}. "
        f"Revoked sessions: {result.revoked_sessions_count}; "
        f"revoked challenges: {result.revoked_challenges_count}; "
        f"disabled pending TOTP enrollments: {result.disabled_pending_totp_count}. "
        "Active TOTP MFA enrollment and recovery codes were preserved.",
        file=stdout,
    )
    return 0


def run_auth_cli(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    input_fn: Callable[[str], str] = input,
    getpass_fn: Callable[[str], str] = getpass.getpass,
    stdin_isatty_fn: Callable[[], bool] = _default_stdin_isatty,
    db_manager_factory: Callable[[Settings], DatabaseManager] = DatabaseManager,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the ViralFlow authentication CLI and return a POSIX exit code."""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    raw_args = list(sys.argv[1:] if argv is None else argv)

    if _contains_password_cli_argument(raw_args):
        print(
            "Passwords must not be supplied via command-line arguments. "
            "Use the interactive hidden prompt instead.",
            file=err,
        )
        return 2

    parser = _build_parser(stdout=out, stderr=err)
    try:
        parsed = parser.parse_args(raw_args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    resolved_settings = _resolve_settings(settings, stderr=err)
    if resolved_settings is None:
        return 1

    if parsed.command == "bootstrap-admin":
        return _handle_bootstrap_admin(
            resolved_settings,
            input_fn=input_fn,
            getpass_fn=getpass_fn,
            stdin_isatty_fn=stdin_isatty_fn,
            db_manager_factory=db_manager_factory,
            stdout=out,
            stderr=err,
        )
    if parsed.command == "reset-password":
        return _handle_reset_password(
            resolved_settings,
            getpass_fn=getpass_fn,
            stdin_isatty_fn=stdin_isatty_fn,
            db_manager_factory=db_manager_factory,
            stdout=out,
            stderr=err,
        )

    print("Unknown command.", file=err)
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for ``python -m app.cli.auth``."""
    return run_auth_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
