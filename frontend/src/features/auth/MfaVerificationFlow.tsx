import { ArrowLeft, KeyRound, Loader2, ShieldCheck } from "lucide-react";
import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";

import { Alert, Button, Input } from "@/components/ui";
import { OTP_CODE_LENGTH } from "@/features/auth/otp";
import { OtpCodeInput } from "@/features/auth/OtpCodeInput";
import { useChallengeExpiration, useRetryCountdown } from "@/features/auth/useCountdown";
import { useAuth } from "@/hooks/useAuth";
import { isApiError, isBackendUnavailableError } from "@/services/apiError";

export interface MfaVerificationFlowProps {
  readonly challengeExpiresAt: string;
  readonly onVerified: () => Promise<void>;
  readonly onCancel: () => void;
}

type VerificationMode = "totp" | "recovery";

export function MfaVerificationFlow({
  challengeExpiresAt,
  onVerified,
  onCancel,
}: MfaVerificationFlowProps) {
  const { api } = useAuth();
  const [mode, setMode] = useState<VerificationMode>("totp");
  const [totpCode, setTotpCode] = useState("");
  const [recoveryCode, setRecoveryCode] = useState("");
  const [fieldError, setFieldError] = useState<string | undefined>(undefined);
  const [formError, setFormError] = useState<string | null>(null);
  const [challengeInvalid, setChallengeInvalid] = useState(false);
  const [isSubmitting, setIsSubmitting] = useState(false);

  const mountedRef = useRef(true);
  const submittingRef = useRef(false);

  const { remainingSeconds, isCoolingDown, startCountdown, resetCountdown } = useRetryCountdown();

  const handleChallengeExpired = useCallback(() => {
    setTotpCode("");
    setRecoveryCode("");
    setChallengeInvalid(true);
  }, []);

  useChallengeExpiration(challengeExpiresAt, handleChallengeExpired);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      setTotpCode("");
      setRecoveryCode("");
    };
  }, []);

  function handleBackToSignIn() {
    setTotpCode("");
    setRecoveryCode("");
    onCancel();
  }

  function handleModeSwitch(nextMode: VerificationMode) {
    setTotpCode("");
    setRecoveryCode("");
    setFieldError(undefined);
    setFormError(null);
    setMode(nextMode);
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submittingRef.current || isCoolingDown || challengeInvalid) {
      return;
    }

    if (mode === "totp") {
      if (totpCode.length !== OTP_CODE_LENGTH) {
        setFieldError("Enter the 6-digit code from your authenticator app.");
        return;
      }
    } else if (recoveryCode.trim().length === 0) {
      setFieldError("Enter one of your unused recovery codes.");
      return;
    }

    submittingRef.current = true;
    setIsSubmitting(true);
    setFieldError(undefined);
    setFormError(null);

    try {
      if (mode === "totp") {
        await api.verifyMfaCode({ code: totpCode });
      } else {
        await api.redeemMfaRecoveryCode({ recovery_code: recoveryCode.trim() });
      }

      if (!mountedRef.current) return;
      setTotpCode("");
      setRecoveryCode("");
      resetCountdown();
      await onVerified();
    } catch (error) {
      if (!mountedRef.current) return;
      setTotpCode("");
      setRecoveryCode("");

      if (isApiError(error)) {
        if (error.status === 401 && error.code === "invalid_challenge") {
          setChallengeInvalid(true);
          setFormError("Your verification challenge expired or reached its attempt limit.");
        } else if (error.status === 401 && error.code === "invalid_mfa_code") {
          setFormError(
            mode === "totp"
              ? "Invalid authentication code. Check your authenticator app and try again."
              : "Invalid or already used recovery code. Try another code.",
          );
        } else if (error.status === 429 || error.code === "rate_limited") {
          startCountdown(error.retryAfterSeconds ?? 30);
          setFormError("Too many verification attempts. Please wait before trying again.");
        } else if (error.status === 403 && error.code === "csrf_failed") {
          setFormError("Security verification refreshed. Please submit again.");
        } else if (isBackendUnavailableError(error)) {
          setFormError("Unable to reach the authentication service. Please try again shortly.");
        } else {
          setFormError(error.message);
        }
      } else {
        setFormError("Unable to verify your code right now. Please try again.");
      }
    } finally {
      submittingRef.current = false;
      if (mountedRef.current) {
        setIsSubmitting(false);
      }
    }
  }

  if (challengeInvalid) {
    return (
      <div className="space-y-4">
        <Alert variant="warning" title="Verification challenge expired">
          {formError ?? "Your two-factor verification window expired. Sign in again to continue."}
        </Alert>
        <Button type="button" onClick={handleBackToSignIn} className="w-full min-h-[44px]">
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          <span>Back to sign in</span>
        </Button>
      </div>
    );
  }

  return (
    <form onSubmit={handleSubmit} noValidate className="space-y-4">
      {formError && (
        <Alert
          variant={isCoolingDown ? "warning" : "error"}
          title={isCoolingDown ? "Temporarily rate limited" : "Verification failed"}
        >
          {isCoolingDown
            ? `Too many verification attempts. Try again in ${remainingSeconds}s.`
            : formError}
        </Alert>
      )}

      {mode === "totp" ? (
        <OtpCodeInput
          label="Authenticator code"
          hint="Enter or paste the 6-digit code from your authenticator app."
          value={totpCode}
          disabled={isSubmitting}
          error={fieldError}
          autoFocus
          onChange={(digits) => {
            setTotpCode(digits);
            if (fieldError) setFieldError(undefined);
          }}
        />
      ) : (
        <Input
          label="Single-use recovery code"
          name="recovery_code"
          type="text"
          autoComplete="off"
          autoCapitalize="characters"
          autoCorrect="off"
          spellCheck={false}
          placeholder="XXXX-XXXX-XXXX"
          hint="Each recovery code can be used once to sign in."
          value={recoveryCode}
          disabled={isSubmitting}
          error={fieldError}
          autoFocus
          onChange={(event) => {
            setRecoveryCode(event.target.value);
            if (fieldError) setFieldError(undefined);
          }}
        />
      )}

      <Button
        type="submit"
        disabled={isSubmitting || isCoolingDown}
        className="w-full min-h-[44px]"
      >
        {isSubmitting ? (
          <>
            <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            <span>Verifying…</span>
          </>
        ) : isCoolingDown ? (
          <span>Try again in {remainingSeconds}s</span>
        ) : mode === "totp" ? (
          <>
            <ShieldCheck className="h-4 w-4" aria-hidden="true" />
            <span>Verify &amp; Sign In</span>
          </>
        ) : (
          <>
            <KeyRound className="h-4 w-4" aria-hidden="true" />
            <span>Verify Recovery Code</span>
          </>
        )}
      </Button>

      <div className="flex flex-col gap-1.5 pt-1">
        <Button
          type="button"
          variant="secondary"
          disabled={isSubmitting}
          onClick={() => handleModeSwitch(mode === "totp" ? "recovery" : "totp")}
          className="w-full min-h-[44px]"
        >
          {mode === "totp" ? "Use a recovery code instead" : "Use authenticator code instead"}
        </Button>

        <Button
          type="button"
          variant="ghost"
          disabled={isSubmitting}
          onClick={handleBackToSignIn}
          className="w-full min-h-[44px]"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          <span>Back to sign in</span>
        </Button>
      </div>
    </form>
  );
}
