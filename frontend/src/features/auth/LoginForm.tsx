import { Eye, EyeOff, Loader2, LogIn } from "lucide-react";
import { type FormEvent, useEffect, useId, useRef, useState } from "react";

import { Alert, Button, Input } from "@/components/ui";
import { useRetryCountdown } from "@/features/auth/useCountdown";
import { useAuth } from "@/hooks/useAuth";
import { isApiError, isBackendUnavailableError } from "@/services/apiError";
import type { LoginChallengeResponse } from "@/types/auth";

const BASIC_EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

export interface LoginFormProps {
  readonly onChallengeCreated: (challenge: LoginChallengeResponse) => void;
}

export function LoginForm({ onChallengeCreated }: LoginFormProps) {
  const { api } = useAuth();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [emailError, setEmailError] = useState<string | undefined>(undefined);
  const [passwordError, setPasswordError] = useState<string | undefined>(undefined);
  const [formError, setFormError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);

  const submittingRef = useRef(false);
  const passwordInputId = useId();
  const passwordErrorId = `${passwordInputId}-error`;
  const { remainingSeconds, isCoolingDown, startCountdown, resetCountdown } = useRetryCountdown();

  // Clear password from transient memory if component unmounts.
  useEffect(() => {
    return () => {
      setPassword("");
    };
  }, []);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submittingRef.current || isCoolingDown) {
      return;
    }

    const trimmedEmail = email.trim();
    let hasValidationError = false;

    if (trimmedEmail === "") {
      setEmailError("Enter your administrator email address.");
      hasValidationError = true;
    } else if (!BASIC_EMAIL_PATTERN.test(trimmedEmail)) {
      setEmailError("Enter a valid email address.");
      hasValidationError = true;
    } else {
      setEmailError(undefined);
    }

    if (password.length === 0) {
      setPasswordError("Enter your password.");
      hasValidationError = true;
    } else {
      setPasswordError(undefined);
    }

    if (hasValidationError) {
      setFormError(null);
      return;
    }

    submittingRef.current = true;
    setIsSubmitting(true);
    setFormError(null);

    try {
      const challenge = await api.login({
        email: trimmedEmail,
        password,
      });

      // Immediately clear transient credentials before moving to the MFA step.
      setPassword("");
      setShowPassword(false);
      resetCountdown();
      onChallengeCreated(challenge);
    } catch (error) {
      if (isApiError(error)) {
        if (error.status === 401 || error.code === "invalid_credentials") {
          setFormError("Invalid email or password.");
        } else if (error.status === 429 || error.code === "rate_limited") {
          startCountdown(error.retryAfterSeconds ?? 30);
          setFormError("Too many sign-in attempts. Please wait before trying again.");
        } else if (error.status === 403 && error.code === "csrf_failed") {
          setFormError("Security verification refreshed. Please submit the form again.");
        } else if (isBackendUnavailableError(error)) {
          setFormError(
            "Unable to reach the authentication service right now. Please try again shortly.",
          );
        } else if (error.status === 422) {
          setFormError("Check your email and password and try again.");
        } else {
          setFormError(error.message);
        }
      } else {
        setFormError("Unable to complete sign in right now. Please try again.");
      }
    } finally {
      submittingRef.current = false;
      setIsSubmitting(false);
    }
  }

  return (
    <form onSubmit={handleSubmit} noValidate className="space-y-4">
      {formError && (
        <Alert
          variant={isCoolingDown ? "warning" : "error"}
          title={isCoolingDown ? "Temporarily rate limited" : "Sign-in failed"}
        >
          {isCoolingDown
            ? `Too many sign-in attempts. Try again in ${remainingSeconds}s.`
            : formError}
        </Alert>
      )}

      <Input
        label="Email address"
        name="email"
        type="email"
        autoComplete="username"
        inputMode="email"
        autoCapitalize="none"
        autoCorrect="off"
        spellCheck={false}
        placeholder="admin@viralflow.studio"
        value={email}
        disabled={isSubmitting}
        error={emailError}
        onChange={(event) => {
          setEmail(event.target.value);
          if (emailError) setEmailError(undefined);
        }}
      />

      <div className="flex w-full flex-col gap-1.5">
        <label htmlFor={passwordInputId} className="text-sm font-medium text-foreground">
          Password
        </label>
        <div className="relative flex items-center">
          <input
            id={passwordInputId}
            name="password"
            type={showPassword ? "text" : "password"}
            autoComplete="current-password"
            value={password}
            disabled={isSubmitting}
            aria-invalid={passwordError ? true : undefined}
            aria-describedby={passwordError ? passwordErrorId : undefined}
            placeholder="Enter your password"
            onChange={(event) => {
              setPassword(event.target.value);
              if (passwordError) setPasswordError(undefined);
            }}
            className={`h-11 w-full rounded-lg border bg-surface-secondary pl-3 pr-12 text-sm text-foreground placeholder:text-foreground-muted transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-background disabled:cursor-not-allowed disabled:opacity-50 ${
              passwordError
                ? "border-[var(--vf-error-fg)]"
                : "border-border hover:border-foreground-muted/60"
            }`}
          />
          <button
            type="button"
            onClick={() => setShowPassword((prev) => !prev)}
            disabled={isSubmitting}
            aria-label={showPassword ? "Hide password" : "Show password"}
            className="absolute right-0.5 inline-flex h-10 w-10 items-center justify-center rounded-md text-foreground-secondary transition-colors hover:bg-surface-secondary hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:pointer-events-none disabled:opacity-50"
          >
            {showPassword ? (
              <EyeOff className="h-4 w-4" aria-hidden="true" />
            ) : (
              <Eye className="h-4 w-4" aria-hidden="true" />
            )}
          </button>
        </div>
        {passwordError && (
          <p id={passwordErrorId} role="alert" className="text-xs text-[var(--vf-error-fg)]">
            {passwordError}
          </p>
        )}
      </div>

      <Button
        type="submit"
        disabled={isSubmitting || isCoolingDown}
        className="w-full min-h-[44px]"
      >
        {isSubmitting ? (
          <>
            <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            <span>Signing in…</span>
          </>
        ) : isCoolingDown ? (
          <span>Try again in {remainingSeconds}s</span>
        ) : (
          <>
            <LogIn className="h-4 w-4" aria-hidden="true" />
            <span>Sign In</span>
          </>
        )}
      </Button>
    </form>
  );
}
