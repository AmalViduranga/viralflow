import {
  ArrowLeft,
  Check,
  CheckCircle2,
  Copy,
  Eye,
  EyeOff,
  KeyRound,
  Loader2,
  RefreshCw,
  ShieldCheck,
} from "lucide-react";
import { QRCodeSVG } from "qrcode.react";
import { type FormEvent, useCallback, useEffect, useId, useRef, useState } from "react";

import { Alert, Badge, Button, Skeleton } from "@/components/ui";
import { OTP_CODE_LENGTH } from "@/features/auth/otp";
import { OtpCodeInput } from "@/features/auth/OtpCodeInput";
import { useChallengeExpiration, useRetryCountdown } from "@/features/auth/useCountdown";
import { useAuth } from "@/hooks/useAuth";
import { isApiError, isBackendUnavailableError } from "@/services/apiError";
import type { MfaEnrollResponse } from "@/types/auth";

export interface MfaEnrollmentFlowProps {
  readonly challengeExpiresAt: string;
  readonly onRecoveryPhaseChange: (showingRecoveryCodes: boolean) => void;
  readonly onComplete: () => Promise<void>;
  readonly onCancel: () => void;
}

function formatManualKey(raw: string): string {
  return raw.replace(/(.{4})/g, "$1 ").trim();
}

export function MfaEnrollmentFlow({
  challengeExpiresAt,
  onRecoveryPhaseChange,
  onComplete,
  onCancel,
}: MfaEnrollmentFlowProps) {
  const { api } = useAuth();
  const [provisioning, setProvisioning] = useState<MfaEnrollResponse | null>(null);
  const [isLoadingProvisioning, setIsLoadingProvisioning] = useState(true);
  const [provisioningError, setProvisioningError] = useState<string | null>(null);
  const [challengeInvalid, setChallengeInvalid] = useState(false);

  const [manualKeyVisible, setManualKeyVisible] = useState(false);
  const [keyCopied, setKeyCopied] = useState(false);
  const [copyFeedbackError, setCopyFeedbackError] = useState<string | null>(null);

  const [code, setCode] = useState("");
  const [codeError, setCodeError] = useState<string | undefined>(undefined);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);

  const [recoveryCodes, setRecoveryCodes] = useState<string[] | null>(null);
  const [recoveryCopied, setRecoveryCopied] = useState(false);
  const [recoveryAcknowledged, setRecoveryAcknowledged] = useState(false);
  const [isCompleting, setIsCompleting] = useState(false);

  const mountedRef = useRef(true);
  const hasInitiatedEnrollRef = useRef(false);
  const enrollGenerationRef = useRef(0);
  const enrollAbortRef = useRef<AbortController | null>(null);
  const challengeInvalidRef = useRef(false);
  const submittingRef = useRef(false);
  const copyTimerRef = useRef<ReturnType<typeof globalThis.setTimeout> | null>(null);
  const ackCheckboxId = useId();

  const { remainingSeconds, isCoolingDown, startCountdown, resetCountdown } = useRetryCountdown();

  const invalidatePendingProvisioning = useCallback(() => {
    enrollGenerationRef.current += 1;
    enrollAbortRef.current?.abort();
    enrollAbortRef.current = null;
  }, []);

  const handleChallengeExpired = useCallback(() => {
    if (!recoveryCodes) {
      challengeInvalidRef.current = true;
      invalidatePendingProvisioning();
      setProvisioning(null);
      setManualKeyVisible(false);
      setCode("");
      setIsLoadingProvisioning(false);
      setChallengeInvalid(true);
    }
  }, [invalidatePendingProvisioning, recoveryCodes]);

  useChallengeExpiration(recoveryCodes ? null : challengeExpiresAt, handleChallengeExpired);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (copyTimerRef.current !== null) {
        globalThis.clearTimeout(copyTimerRef.current);
      }
      setProvisioning(null);
      setCode("");
      setRecoveryCodes(null);
    };
  }, []);

  const loadProvisioning = useCallback(async () => {
    invalidatePendingProvisioning();
    const requestGen = enrollGenerationRef.current;
    const controller = new AbortController();
    enrollAbortRef.current = controller;
    challengeInvalidRef.current = false;

    setIsLoadingProvisioning(true);
    setProvisioningError(null);
    setChallengeInvalid(false);

    try {
      const response = await api.startMfaEnrollment(controller.signal);
      if (
        !mountedRef.current ||
        requestGen !== enrollGenerationRef.current ||
        challengeInvalidRef.current
      ) {
        return;
      }
      setProvisioning(response);
      setManualKeyVisible(false);
    } catch (error) {
      if (
        !mountedRef.current ||
        requestGen !== enrollGenerationRef.current ||
        challengeInvalidRef.current
      ) {
        return;
      }
      if (error instanceof DOMException && error.name === "AbortError") {
        return;
      }
      if (isApiError(error)) {
        if (error.status === 401 && error.code === "invalid_challenge") {
          challengeInvalidRef.current = true;
          setChallengeInvalid(true);
          setProvisioningError("Your sign-in challenge expired. Sign in again to set up 2FA.");
        } else if (error.status === 409 && error.code === "mfa_already_active") {
          challengeInvalidRef.current = true;
          setChallengeInvalid(true);
          setProvisioningError(
            "Two-factor authentication is already active for this account. Return to sign in.",
          );
        } else if (error.status === 429 || error.code === "rate_limited") {
          startCountdown(error.retryAfterSeconds ?? 30);
          setProvisioningError("Too many requests. Wait for the cooldown before retrying.");
        } else if (isBackendUnavailableError(error)) {
          setProvisioningError("Unable to reach the authentication service. Please try again.");
        } else {
          setProvisioningError(error.message);
        }
      } else {
        setProvisioningError("Unable to start two-factor setup right now.");
      }
    } finally {
      if (enrollAbortRef.current === controller) {
        enrollAbortRef.current = null;
      }
      if (
        mountedRef.current &&
        requestGen === enrollGenerationRef.current &&
        !challengeInvalidRef.current
      ) {
        setIsLoadingProvisioning(false);
      }
    }
  }, [api, invalidatePendingProvisioning, startCountdown]);

  useEffect(() => {
    if (hasInitiatedEnrollRef.current) {
      return;
    }
    hasInitiatedEnrollRef.current = true;
    void loadProvisioning();
  }, [loadProvisioning]);

  async function copyText(text: string, onSuccess: () => void) {
    setCopyFeedbackError(null);
    try {
      if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
        throw new Error("Clipboard unavailable");
      }
      await navigator.clipboard.writeText(text);
      onSuccess();
      if (copyTimerRef.current !== null) {
        globalThis.clearTimeout(copyTimerRef.current);
      }
      copyTimerRef.current = globalThis.setTimeout(() => {
        if (mountedRef.current) {
          setKeyCopied(false);
          setRecoveryCopied(false);
        }
      }, 2500);
    } catch {
      setCopyFeedbackError("Clipboard copy is unavailable. Copy the value manually.");
    }
  }

  function handleBackToSignIn() {
    challengeInvalidRef.current = true;
    invalidatePendingProvisioning();
    setProvisioning(null);
    setManualKeyVisible(false);
    setCode("");
    setRecoveryCodes(null);
    onRecoveryPhaseChange(false);
    onCancel();
  }

  async function handleConfirmSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submittingRef.current || isCoolingDown || challengeInvalid) {
      return;
    }

    if (code.length !== OTP_CODE_LENGTH) {
      setCodeError("Enter the 6-digit code from your authenticator app.");
      return;
    }

    submittingRef.current = true;
    setIsSubmitting(true);
    setCodeError(undefined);
    setSubmitError(null);

    try {
      const result = await api.confirmMfaEnrollment({ code });
      if (!mountedRef.current) return;

      // Clear enrollment secrets immediately and hold navigation until recovery codes are acknowledged.
      setProvisioning(null);
      setManualKeyVisible(false);
      setCode("");
      resetCountdown();
      onRecoveryPhaseChange(true);
      setRecoveryCodes(result.recovery_codes);
    } catch (error) {
      if (!mountedRef.current) return;
      setCode("");
      if (isApiError(error)) {
        if (error.status === 401 && error.code === "invalid_challenge") {
          setProvisioning(null);
          setManualKeyVisible(false);
          setChallengeInvalid(true);
          setSubmitError("Your sign-in challenge expired or reached its attempt limit.");
        } else if (error.status === 401 && error.code === "invalid_mfa_code") {
          setSubmitError(
            "Invalid authentication code. Check your authenticator app and try again.",
          );
        } else if (error.status === 429 || error.code === "rate_limited") {
          startCountdown(error.retryAfterSeconds ?? 30);
          setSubmitError("Too many verification attempts. Please wait before trying again.");
        } else if (error.status === 403 && error.code === "csrf_failed") {
          setSubmitError("Security verification refreshed. Please submit the code again.");
        } else if (isBackendUnavailableError(error)) {
          setSubmitError("Unable to reach the authentication service. Please try again.");
        } else {
          setSubmitError(error.message);
        }
      } else {
        setSubmitError("Unable to confirm two-factor setup right now.");
      }
    } finally {
      submittingRef.current = false;
      if (mountedRef.current) {
        setIsSubmitting(false);
      }
    }
  }

  async function handleContinueAfterRecovery() {
    if (!recoveryAcknowledged || isCompleting) {
      return;
    }
    setIsCompleting(true);
    setSubmitError(null);

    try {
      // Clear one-time recovery codes from memory before completing session hydration.
      setRecoveryCodes(null);
      onRecoveryPhaseChange(false);
      await onComplete();
    } catch {
      if (mountedRef.current) {
        setIsCompleting(false);
        setSubmitError(
          "Two-factor authentication is active, but loading your workspace failed. Try again.",
        );
      }
    }
  }

  // Step 2: One-time recovery codes acknowledgment screen
  if (recoveryCodes !== null) {
    return (
      <div className="space-y-4">
        <Alert variant="warning" title="Save your recovery codes now">
          These single-use recovery codes are shown only once. Store them in a secure password
          manager or offline backup in case you lose access to your authenticator device.
        </Alert>

        <div
          aria-label="Single-use recovery codes"
          className="grid grid-cols-1 gap-2 rounded-xl border border-border bg-surface-secondary p-3.5 sm:grid-cols-2"
        >
          {recoveryCodes.map((item, idx) => (
            <div
              key={`${idx}-${item}`}
              className="rounded-lg border border-border/70 bg-card px-3 py-2 text-center font-mono text-xs font-semibold tracking-wider text-foreground select-all"
            >
              {item}
            </div>
          ))}
        </div>

        {copyFeedbackError && (
          <p role="alert" className="text-xs text-[var(--vf-error-fg)]">
            {copyFeedbackError}
          </p>
        )}

        <Button
          type="button"
          variant="secondary"
          onClick={() => {
            void copyText(recoveryCodes.join("\n"), () => setRecoveryCopied(true));
          }}
          className="w-full min-h-[44px]"
        >
          {recoveryCopied ? (
            <>
              <Check className="h-4 w-4 text-[var(--vf-success-fg)]" aria-hidden="true" />
              <span>Recovery codes copied</span>
            </>
          ) : (
            <>
              <Copy className="h-4 w-4" aria-hidden="true" />
              <span>Copy recovery codes</span>
            </>
          )}
        </Button>

        <label
          htmlFor={ackCheckboxId}
          className="flex cursor-pointer items-start gap-3 rounded-lg border border-border bg-surface-secondary/70 p-3 text-xs leading-relaxed text-foreground-secondary"
        >
          <input
            id={ackCheckboxId}
            type="checkbox"
            checked={recoveryAcknowledged}
            onChange={(event) => setRecoveryAcknowledged(event.target.checked)}
            className="mt-0.5 h-4 w-4 shrink-0 rounded border-border accent-[var(--vf-primary)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
          />
          <span>
            I have saved these recovery codes in a secure location and understand they cannot be
            viewed again.
          </span>
        </label>

        {submitError && (
          <Alert variant="error" title="Workspace load failed">
            {submitError}
          </Alert>
        )}

        <Button
          type="button"
          disabled={!recoveryAcknowledged || isCompleting}
          onClick={() => {
            void handleContinueAfterRecovery();
          }}
          className="w-full min-h-[44px]"
        >
          {isCompleting ? (
            <>
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
              <span>Opening workspace…</span>
            </>
          ) : (
            <>
              <CheckCircle2 className="h-4 w-4" aria-hidden="true" />
              <span>Continue to ViralFlow</span>
            </>
          )}
        </Button>
      </div>
    );
  }

  // Expired or invalid enrollment challenge
  if (challengeInvalid) {
    return (
      <div className="space-y-4">
        <Alert variant="warning" title="Verification challenge expired">
          {provisioningError ??
            submitError ??
            "Your sign-in session expired before two-factor setup was completed. Sign in again to continue."}
        </Alert>
        <Button type="button" onClick={handleBackToSignIn} className="w-full min-h-[44px]">
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          <span>Back to sign in</span>
        </Button>
      </div>
    );
  }

  // Loading provisioning state
  if (isLoadingProvisioning) {
    return (
      <div className="space-y-4" aria-busy="true" aria-live="polite">
        <p className="text-xs text-foreground-secondary">
          Preparing your authenticator setup locally…
        </p>
        <div className="flex justify-center">
          <Skeleton className="h-48 w-48 rounded-xl" />
        </div>
        <Skeleton className="h-11 w-full rounded-lg" />
        <Button
          type="button"
          variant="ghost"
          onClick={handleBackToSignIn}
          className="w-full min-h-[44px]"
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
          <span>Back to sign in</span>
        </Button>
      </div>
    );
  }

  // Provisioning failed (retryable)
  if (!provisioning) {
    return (
      <div className="space-y-4">
        <Alert variant="error" title="Could not start 2FA setup">
          {provisioningError ?? "Unable to prepare authenticator setup right now."}
        </Alert>
        <div className="flex flex-col gap-2 sm:flex-row">
          <Button
            type="button"
            disabled={isCoolingDown}
            onClick={() => {
              void loadProvisioning();
            }}
            className="flex-1 min-h-[44px]"
          >
            <RefreshCw className="h-4 w-4" aria-hidden="true" />
            <span>{isCoolingDown ? `Try again in ${remainingSeconds}s` : "Try again"}</span>
          </Button>
          <Button
            type="button"
            variant="secondary"
            onClick={handleBackToSignIn}
            className="flex-1 min-h-[44px]"
          >
            <ArrowLeft className="h-4 w-4" aria-hidden="true" />
            <span>Back to sign in</span>
          </Button>
        </div>
      </div>
    );
  }

  // Step 1: Local QR code + manual entry key + 6-digit confirmation form
  return (
    <div className="space-y-5">
      <ol className="space-y-1.5 text-xs leading-relaxed text-foreground-secondary">
        <li>
          1. Open <strong className="text-foreground">Google Authenticator</strong> (or any TOTP
          authenticator app).
        </li>
        <li>2. Scan the QR code below, or reveal and enter the setup key manually.</li>
        <li>3. Enter the 6-digit code shown in your app to activate two-factor protection.</li>
      </ol>

      <div className="flex flex-col items-center gap-3 rounded-xl border border-border bg-surface-secondary p-4">
        <div
          className="rounded-xl bg-white p-3 shadow-sm"
          role="img"
          aria-label="Two-factor authenticator QR code generated locally"
        >
          <QRCodeSVG
            value={provisioning.otpauth_uri}
            size={180}
            level="M"
            marginSize={1}
            bgColor="#FFFFFF"
            fgColor="#111118"
          />
        </div>
        <div className="flex flex-wrap items-center justify-center gap-2 text-[11px] text-foreground-muted">
          <Badge variant="outline">{provisioning.issuer}</Badge>
          <span>
            {provisioning.digits} digits · {provisioning.period_seconds}s window
          </span>
        </div>
      </div>

      <div className="space-y-2 rounded-xl border border-border bg-surface-secondary/60 p-3">
        <div className="flex items-center justify-between gap-2">
          <span className="inline-flex items-center gap-1.5 text-xs font-medium text-foreground">
            <KeyRound className="h-3.5 w-3.5 text-accent" aria-hidden="true" />
            Manual setup key
          </span>
          <div className="flex items-center gap-1.5">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              aria-expanded={manualKeyVisible}
              onClick={() => setManualKeyVisible((prev) => !prev)}
            >
              {manualKeyVisible ? (
                <>
                  <EyeOff className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Hide key</span>
                </>
              ) : (
                <>
                  <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Reveal key</span>
                </>
              )}
            </Button>
            <Button
              type="button"
              variant="secondary"
              size="sm"
              onClick={() => {
                void copyText(provisioning.manual_entry_key, () => setKeyCopied(true));
              }}
            >
              {keyCopied ? (
                <>
                  <Check className="h-3.5 w-3.5 text-[var(--vf-success-fg)]" aria-hidden="true" />
                  <span>Copied</span>
                </>
              ) : (
                <>
                  <Copy className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Copy key</span>
                </>
              )}
            </Button>
          </div>
        </div>
        <p className="break-all rounded-lg bg-card px-3 py-2 font-mono text-xs text-foreground">
          {manualKeyVisible
            ? formatManualKey(provisioning.manual_entry_key)
            : "•••• •••• •••• •••• •••• ••••"}
        </p>
        {copyFeedbackError && (
          <p role="alert" className="text-xs text-[var(--vf-error-fg)]">
            {copyFeedbackError}
          </p>
        )}
      </div>

      <form onSubmit={handleConfirmSubmit} noValidate className="space-y-4">
        {submitError && (
          <Alert
            variant={isCoolingDown ? "warning" : "error"}
            title={isCoolingDown ? "Temporarily rate limited" : "Verification failed"}
          >
            {isCoolingDown
              ? `Too many verification attempts. Try again in ${remainingSeconds}s.`
              : submitError}
          </Alert>
        )}

        <OtpCodeInput
          label="Confirmation code"
          hint="Enter the 6-digit code displayed in your authenticator app."
          value={code}
          disabled={isSubmitting}
          error={codeError}
          onChange={(digits) => {
            setCode(digits);
            if (codeError) setCodeError(undefined);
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
              <span>Activating 2FA…</span>
            </>
          ) : isCoolingDown ? (
            <span>Try again in {remainingSeconds}s</span>
          ) : (
            <>
              <ShieldCheck className="h-4 w-4" aria-hidden="true" />
              <span>Verify &amp; Enable 2FA</span>
            </>
          )}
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
      </form>
    </div>
  );
}
