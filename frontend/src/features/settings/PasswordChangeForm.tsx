import { Eye, EyeOff, KeyRound, Loader2 } from "lucide-react";
import { type FormEvent, useEffect, useId, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { AUTH_QUERY_KEYS } from "@/app/queryClient";
import {
  Alert,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui";
import { OTP_CODE_LENGTH } from "@/features/auth/otp";
import { OtpCodeInput } from "@/features/auth/OtpCodeInput";
import { useRetryCountdown } from "@/features/auth/useCountdown";
import { useAuth } from "@/hooks/useAuth";
import { useSensitivePwaLock } from "@/hooks/usePwa";
import { isApiError, isAuthFailureError, isBackendUnavailableError } from "@/services/apiError";

const MIN_PASSWORD_LENGTH = 14;
const MAX_PASSWORD_LENGTH = 128;

interface PasswordFieldProps {
  readonly id: string;
  readonly name: string;
  readonly label: string;
  readonly autoComplete: string;
  readonly placeholder: string;
  readonly value: string;
  readonly visible: boolean;
  readonly disabled: boolean;
  readonly error?: string;
  readonly hint?: string;
  readonly onChange: (value: string) => void;
  readonly onToggleVisible: () => void;
}

function PasswordField({
  id,
  name,
  label,
  autoComplete,
  placeholder,
  value,
  visible,
  disabled,
  error,
  hint,
  onChange,
  onToggleVisible,
}: PasswordFieldProps) {
  const errorId = `${id}-error`;
  const hintId = `${id}-hint`;
  const describedBy = [error ? errorId : undefined, hint && !error ? hintId : undefined]
    .filter(Boolean)
    .join(" ");

  return (
    <div className="flex w-full flex-col gap-1.5">
      <label htmlFor={id} className="text-sm font-medium text-foreground">
        {label}
      </label>
      <div className="relative flex items-center">
        <input
          id={id}
          name={name}
          type={visible ? "text" : "password"}
          autoComplete={autoComplete}
          value={value}
          disabled={disabled}
          aria-invalid={error ? true : undefined}
          aria-describedby={describedBy || undefined}
          placeholder={placeholder}
          onChange={(event) => onChange(event.target.value)}
          className={`h-11 w-full rounded-lg border bg-surface-secondary pl-3 pr-12 text-sm text-foreground placeholder:text-foreground-muted transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-background disabled:cursor-not-allowed disabled:opacity-50 ${
            error ? "border-[var(--vf-error-fg)]" : "border-border hover:border-foreground-muted/60"
          }`}
        />
        <button
          type="button"
          onClick={onToggleVisible}
          disabled={disabled}
          aria-label={visible ? `Hide ${label.toLowerCase()}` : `Show ${label.toLowerCase()}`}
          className="absolute right-0.5 inline-flex h-10 w-10 items-center justify-center rounded-md text-foreground-secondary transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:pointer-events-none disabled:opacity-50"
        >
          {visible ? (
            <EyeOff className="h-4 w-4" aria-hidden="true" />
          ) : (
            <Eye className="h-4 w-4" aria-hidden="true" />
          )}
        </button>
      </div>
      {error && (
        <p id={errorId} role="alert" className="text-xs text-[var(--vf-error-fg)]">
          {error}
        </p>
      )}
      {hint && !error && (
        <p id={hintId} className="text-xs text-foreground-muted">
          {hint}
        </p>
      )}
    </div>
  );
}

export function PasswordChangeForm() {
  const { api, refreshAccountState, handleUnauthorized } = useAuth();
  const queryClient = useQueryClient();

  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [totpCode, setTotpCode] = useState("");

  const [showCurrent, setShowCurrent] = useState(false);
  const [showNew, setShowNew] = useState(false);
  const [showConfirm, setShowConfirm] = useState(false);

  const [currentError, setCurrentError] = useState<string | undefined>(undefined);
  const [newError, setNewError] = useState<string | undefined>(undefined);
  const [confirmError, setConfirmError] = useState<string | undefined>(undefined);
  const [totpError, setTotpError] = useState<string | undefined>(undefined);

  const [formError, setFormError] = useState<string | null>(null);
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);

  const submittingRef = useRef(false);
  const currentId = useId();
  const newId = useId();
  const confirmId = useId();

  const { remainingSeconds, isCoolingDown, startCountdown, resetCountdown } = useRetryCountdown();

  useSensitivePwaLock(
    isSubmitting ||
      currentPassword.length > 0 ||
      newPassword.length > 0 ||
      confirmPassword.length > 0 ||
      totpCode.length > 0,
  );

  useEffect(() => {
    return () => {
      setCurrentPassword("");
      setNewPassword("");
      setConfirmPassword("");
      setTotpCode("");
    };
  }, []);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submittingRef.current || isCoolingDown) {
      return;
    }

    let hasError = false;

    if (currentPassword.length === 0) {
      setCurrentError("Enter your current password.");
      hasError = true;
    } else {
      setCurrentError(undefined);
    }

    if (newPassword.length === 0 || newPassword.trim().length === 0) {
      setNewError("Password cannot be empty or whitespace only.");
      hasError = true;
    } else if (newPassword.length < MIN_PASSWORD_LENGTH) {
      setNewError(`Password must be at least ${MIN_PASSWORD_LENGTH} characters long.`);
      hasError = true;
    } else if (newPassword.length > MAX_PASSWORD_LENGTH) {
      setNewError(`Password must not exceed ${MAX_PASSWORD_LENGTH} characters.`);
      hasError = true;
    } else if (newPassword === currentPassword) {
      setNewError("New password must differ from your current password.");
      hasError = true;
    } else {
      setNewError(undefined);
    }

    if (confirmPassword !== newPassword) {
      setConfirmError("Password confirmation does not match.");
      hasError = true;
    } else {
      setConfirmError(undefined);
    }

    if (totpCode.length !== OTP_CODE_LENGTH) {
      setTotpError("Enter a fresh 6-digit code from your authenticator app.");
      hasError = true;
    } else {
      setTotpError(undefined);
    }

    if (hasError) {
      setFormError(null);
      setSuccessMessage(null);
      return;
    }

    submittingRef.current = true;
    setIsSubmitting(true);
    setFormError(null);
    setSuccessMessage(null);

    try {
      const response = await api.changePassword({
        current_password: currentPassword,
        new_password: newPassword,
        totp_code: totpCode,
      });

      // Immediately wipe transient secret inputs from memory.
      setCurrentPassword("");
      setNewPassword("");
      setConfirmPassword("");
      setTotpCode("");
      setShowCurrent(false);
      setShowNew(false);
      setShowConfirm(false);
      resetCountdown();

      // Backend atomically rotated the current session + CSRF token and revoked peer sessions.
      await Promise.allSettled([
        refreshAccountState(),
        queryClient.invalidateQueries({ queryKey: AUTH_QUERY_KEYS.sessions }),
      ]);

      setSuccessMessage(
        response.other_sessions_revoked
          ? "Password updated. Your current session was rotated and all other devices were signed out."
          : "Password updated and your current session was rotated.",
      );
    } catch (error) {
      setTotpCode("");

      if (isApiError(error) && isAuthFailureError(error)) {
        handleUnauthorized(error);
        return;
      }

      if (isApiError(error)) {
        if (error.status === 401 && error.code === "invalid_credentials") {
          setFormError("Current password is incorrect. Your session remains active.");
        } else if (error.status === 401 && error.code === "invalid_mfa_code") {
          setFormError(
            "Invalid or already used authenticator code. Wait for the next 6-digit code and try again.",
          );
        } else if (error.status === 422) {
          setNewError(error.message);
        } else if (error.status === 429 || error.code === "rate_limited") {
          startCountdown(error.retryAfterSeconds ?? 30);
          setFormError("Too many attempts. Please wait before trying again.");
        } else if (error.status === 403 && error.code === "csrf_failed") {
          setFormError("Security verification refreshed. Please submit the form again.");
        } else if (isBackendUnavailableError(error)) {
          setFormError(
            "Unable to reach the authentication service right now. Please try again shortly.",
          );
        } else {
          setFormError(error.message);
        }
      } else {
        setFormError("Unable to update your password right now. Please try again.");
      }
    } finally {
      submittingRef.current = false;
      setIsSubmitting(false);
    }
  }

  return (
    <Card>
      <CardHeader>
        <div className="flex items-center justify-between gap-2">
          <div>
            <CardTitle>Change Password</CardTitle>
            <CardDescription>
              Requires your current password and a fresh authenticator code. Updating rotates this
              session and signs out all other devices.
            </CardDescription>
          </div>
          <KeyRound className="h-5 w-5 shrink-0 text-accent" aria-hidden="true" />
        </div>
      </CardHeader>
      <CardContent>
        <form onSubmit={handleSubmit} noValidate className="space-y-4">
          {successMessage && (
            <Alert variant="success" title="Password updated">
              {successMessage}
            </Alert>
          )}

          {formError && (
            <Alert
              variant={isCoolingDown ? "warning" : "error"}
              title={isCoolingDown ? "Temporarily rate limited" : "Password change failed"}
            >
              {isCoolingDown ? `Too many attempts. Try again in ${remainingSeconds}s.` : formError}
            </Alert>
          )}

          <PasswordField
            id={currentId}
            name="current_password"
            label="Current password"
            autoComplete="current-password"
            placeholder="Enter current password"
            value={currentPassword}
            visible={showCurrent}
            disabled={isSubmitting}
            error={currentError}
            onChange={(val) => {
              setCurrentPassword(val);
              if (currentError) setCurrentError(undefined);
            }}
            onToggleVisible={() => setShowCurrent((prev) => !prev)}
          />

          <PasswordField
            id={newId}
            name="new_password"
            label="New password"
            autoComplete="new-password"
            placeholder="At least 14 characters (spaces and Unicode allowed)"
            value={newPassword}
            visible={showNew}
            disabled={isSubmitting}
            error={newError}
            hint={`Length: ${newPassword.length} characters (14–128 required; spaces and Unicode supported).`}
            onChange={(val) => {
              setNewPassword(val);
              if (newError) setNewError(undefined);
            }}
            onToggleVisible={() => setShowNew((prev) => !prev)}
          />

          <PasswordField
            id={confirmId}
            name="confirm_password"
            label="Confirm new password"
            autoComplete="new-password"
            placeholder="Re-enter new password"
            value={confirmPassword}
            visible={showConfirm}
            disabled={isSubmitting}
            error={confirmError}
            onChange={(val) => {
              setConfirmPassword(val);
              if (confirmError) setConfirmError(undefined);
            }}
            onToggleVisible={() => setShowConfirm((prev) => !prev)}
          />

          <OtpCodeInput
            label="Fresh authenticator code"
            hint="Enter a current 6-digit code from your authenticator app to authorize this change."
            value={totpCode}
            disabled={isSubmitting}
            error={totpError}
            onChange={(digits) => {
              setTotpCode(digits);
              if (totpError) setTotpError(undefined);
            }}
          />

          <Button
            type="submit"
            disabled={isSubmitting || isCoolingDown}
            className="w-full min-h-[44px]"
          >
            {isSubmitting ? (
              <>
                <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                <span>Updating password…</span>
              </>
            ) : isCoolingDown ? (
              <span>Try again in {remainingSeconds}s</span>
            ) : (
              <span>Update Password</span>
            )}
          </Button>
        </form>
      </CardContent>
    </Card>
  );
}
