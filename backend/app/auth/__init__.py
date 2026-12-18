"""Authentication domain primitives for ViralFlow."""

from app.auth.admin_service import (
    AUDIT_ACTION_ADMIN_BOOTSTRAPPED,
    AUDIT_ACTION_PASSWORD_RESET_CLI,
    AdminAlreadyExistsError,
    AdminLifecycleError,
    AdminNotFoundError,
    BootstrapAdminResult,
    PasswordResetResult,
    bootstrap_admin,
    reset_admin_password,
)
from app.auth.passwords import (
    ARGON2_DEFAULT_ACQUIRE_TIMEOUT_SECONDS,
    ARGON2_DEFAULT_HASH_LEN,
    ARGON2_DEFAULT_SALT_LEN,
    PasswordHasherConfig,
    PasswordHashingConcurrencyError,
    PasswordHashingError,
    PasswordHashingService,
)
from app.auth.validation import (
    PASSWORD_MAX_LENGTH,
    PASSWORD_MIN_LENGTH,
    AuthValidationError,
    EmailValidationError,
    PasswordValidationError,
    normalize_and_validate_email,
    validate_password,
    validate_password_confirmation,
)

__all__ = [
    "ARGON2_DEFAULT_ACQUIRE_TIMEOUT_SECONDS",
    "ARGON2_DEFAULT_HASH_LEN",
    "ARGON2_DEFAULT_SALT_LEN",
    "AUDIT_ACTION_ADMIN_BOOTSTRAPPED",
    "AUDIT_ACTION_PASSWORD_RESET_CLI",
    "AdminAlreadyExistsError",
    "AdminLifecycleError",
    "AdminNotFoundError",
    "AuthValidationError",
    "BootstrapAdminResult",
    "EmailValidationError",
    "PASSWORD_MAX_LENGTH",
    "PASSWORD_MIN_LENGTH",
    "PasswordHasherConfig",
    "PasswordHashingConcurrencyError",
    "PasswordHashingError",
    "PasswordHashingService",
    "PasswordResetResult",
    "PasswordValidationError",
    "bootstrap_admin",
    "normalize_and_validate_email",
    "reset_admin_password",
    "validate_password",
    "validate_password_confirmation",
]
