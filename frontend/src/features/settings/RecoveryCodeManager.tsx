import {
  Check,
  CheckCircle2,
  Copy,
  Download,
  Eye,
  EyeOff,
  Loader2,
  RefreshCw,
  ShieldAlert,
} from "lucide-react";
import { type FormEvent, useEffect, useId, useRef, useState } from "react";

import {
  Alert,
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  ConfirmDialog,
} from "@/components/ui";
import { OTP_CODE_LENGTH } from "@/features/auth/otp";
import { OtpCodeInput } from "@/features/auth/OtpCodeInput";
import { useRetryCountdown } from "@/features/auth/useCountdown";
import { useAuth } from "@/hooks/useAuth";
import { useSensitivePwaLock } from "@/hooks/usePwa";
import { isApiError, isAuthFailureError, isBackendUnavailableError } from "@/services/apiError";

export function RecoveryCodeManager() {
  const { api, user, refreshAccountState, handleUnauthorized } = useAuth();

  const [currentPassword, setCurrentPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [totpCode, setTotpCode] = useState("");
  const [passwordError, setPasswordError] = useState<string | undefined>(undefined);
  const [totpError, setTotpError] = useState<string | undefined>(undefined);
  const [formError, setFormError] = useState<string | null>(null);

  const [confirmOpen, setConfirmOpen] = useState(false);
  const [isSubmitting, setIsSubmitting] = useState(false);

  const [generatedCodes, setGeneratedCodes] = useState<string[] | null>(null);
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState<string | null>(null);
  const [acknowledged, setAcknowledged] = useState(false);
  const [dismissNotice, setDismissNotice] = useState<string | null>(null);

  const submittingRef = useRef(false);
  const copyTimerRef = useRef<ReturnType<typeof globalThis.setTimeout> | null>(null);
  const passwordId = useId();
  const passwordErrorId = `${passwordId}-error`;
  const ackCheckboxId = useId();

  const { remainingSeconds, isCoolingDown, startCountdown, resetCountdown } = useRetryCountdown();

  useSensitivePwaLock(
    isSubmitting ||
      confirmOpen ||
      generatedCodes !== null ||
      currentPassword.length > 0 ||
      totpCode.length > 0,
  );

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        globalThis.clearTimeout(copyTimerRef.current);
      }
      setCurrentPassword("");
      setTotpCode("");
      setGeneratedCodes(null);
    };
  }, []);

  function handleRequestRegenerate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submittingRef.current || isCoolingDown) {
      return;
    }

    let hasError = false;
    if (currentPassword.length === 0) {
      setPasswordError("Enter your current password.");
      hasError = true;
    } else {
      setPasswordError(undefined);
    }

    if (totpCode.length !== OTP_CODE_LENGTH) {
      setTotpError("Enter a fresh 6-digit code from your authenticator app.");
      hasError = true;
    } else {
      setTotpError(undefined);
    }

    if (hasError) {
      setFormError(null);
      return;
    }

    setFormError(null);
    setDismissNotice(null);
    setConfirmOpen(true);
  }

  async function handleConfirmedRegenerate() {
    if (submittingRef.current || isCoolingDown) {
      return;
    }

    submittingRef.current = true;
    setIsSubmitting(true);
    setFormError(null);

    try {
      const response = await api.regenerateRecoveryCodes({
        current_password: currentPassword,
        totp_code: totpCode,
      });

      // Clear strong-reauth credentials immediately.
      setCurrentPassword("");
      setTotpCode("");
      setShowPassword(false);
      setConfirmOpen(false);
      resetCountdown();

      setGeneratedCodes(response.recovery_codes);
      setAcknowledged(false);
      setCopied(false);
      setCopyError(null);

      await refreshAccountState();
    } catch (error) {
      setConfirmOpen(false);
      setTotpCode("");

      if (isApiError(error) && isAuthFailureError(error)) {
        handleUnauthorized(error);
        return;
      }

      if (isApiError(error)) {
        if (error.status === 401 && error.code === "invalid_credentials") {
          setFormError("Current password is incorrect. Existing recovery codes were not changed.");
        } else if (error.status === 401 && error.code === "invalid_mfa_code") {
          setFormError(
            "Invalid or already used authenticator code. Wait for the next 6-digit code and try again.",
          );
        } else if (error.status === 429 || error.code === "rate_limited") {
          startCountdown(error.retryAfterSeconds ?? 30);
          setFormError("Too many attempts. Please wait before trying again.");
        } else if (error.status === 403 && error.code === "csrf_failed") {
          setFormError("Security verification refreshed. Please submit again.");
        } else if (isBackendUnavailableError(error)) {
          setFormError(
            "Unable to reach the authentication service right now. Please try again shortly.",
          );
        } else {
          setFormError(error.message);
        }
      } else {
        setFormError("Unable to regenerate recovery codes right now.");
      }
    } finally {
      submittingRef.current = false;
      setIsSubmitting(false);
    }
  }

  async function handleCopyCodes() {
    if (!generatedCodes) return;
    setCopyError(null);
    try {
      if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
        throw new Error("Clipboard unavailable");
      }
      await navigator.clipboard.writeText(generatedCodes.join("\n"));
      setCopied(true);
      if (copyTimerRef.current !== null) {
        globalThis.clearTimeout(copyTimerRef.current);
      }
      copyTimerRef.current = globalThis.setTimeout(() => setCopied(false), 2500);
    } catch {
      setCopyError("Clipboard copy is unavailable. Download or record the codes manually.");
    }
  }

  function handleDownloadCodes() {
    if (!generatedCodes) return;
    const content = [
      "ViralFlow Single-Use Administrator Recovery Codes",
      `Generated: ${new Date().toISOString()}`,
      "Store offline in a secure location. Each code can be used once.",
      "",
      ...generatedCodes,
      "",
    ].join("\n");

    const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    try {
      const link = document.createElement("a");
      link.href = url;
      link.download = "viralflow-recovery-codes.txt";
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
    } finally {
      URL.revokeObjectURL(url);
    }
  }

  function handleDismissCodes() {
    if (!acknowledged) return;
    setGeneratedCodes(null);
    setAcknowledged(false);
    setCopied(false);
    setCopyError(null);
    setDismissNotice("New recovery codes are active and have been cleared from this screen.");
  }

  const remainingCount = user?.remaining_recovery_codes ?? 0;

  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <CardTitle>Recovery Codes</CardTitle>
            <CardDescription>
              Single-use backup codes for signing in if your authenticator device is unavailable.
            </CardDescription>
          </div>
          <Badge variant={remainingCount <= 2 ? "warning" : "success"}>
            {remainingCount} remaining
          </Badge>
        </div>
      </CardHeader>
      <CardContent className="space-y-4">
        {generatedCodes !== null ? (
          <div className="space-y-4">
            <Alert variant="warning" title="Save your new recovery codes now">
              All previous unused recovery codes have been invalidated. These replacement codes are
              shown only once.
            </Alert>

            <div
              aria-label="Newly generated recovery codes"
              className="grid grid-cols-1 gap-2 rounded-xl border border-border bg-surface-secondary p-3.5 sm:grid-cols-2"
            >
              {generatedCodes.map((code, index) => (
                <div
                  key={`${index}-${code}`}
                  className="rounded-lg border border-border/70 bg-card px-3 py-2 text-center font-mono text-xs font-semibold tracking-wider text-foreground select-all"
                >
                  {code}
                </div>
              ))}
            </div>

            {copyError && (
              <p role="alert" className="text-xs text-[var(--vf-error-fg)]">
                {copyError}
              </p>
            )}

            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <Button
                type="button"
                variant="secondary"
                onClick={() => {
                  void handleCopyCodes();
                }}
                className="min-h-[44px]"
              >
                {copied ? (
                  <>
                    <Check className="h-4 w-4 text-[var(--vf-success-fg)]" aria-hidden="true" />
                    <span>Copied</span>
                  </>
                ) : (
                  <>
                    <Copy className="h-4 w-4" aria-hidden="true" />
                    <span>Copy codes</span>
                  </>
                )}
              </Button>
              <Button
                type="button"
                variant="secondary"
                onClick={handleDownloadCodes}
                className="min-h-[44px]"
              >
                <Download className="h-4 w-4" aria-hidden="true" />
                <span>Download .txt</span>
              </Button>
            </div>

            <label
              htmlFor={ackCheckboxId}
              className="flex cursor-pointer items-start gap-3 rounded-lg border border-border bg-surface-secondary/70 p-3 text-xs leading-relaxed text-foreground-secondary"
            >
              <input
                id={ackCheckboxId}
                type="checkbox"
                checked={acknowledged}
                onChange={(event) => setAcknowledged(event.target.checked)}
                className="mt-0.5 h-4 w-4 shrink-0 rounded border-border accent-[var(--vf-primary)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              />
              <span>
                I have saved these recovery codes in a secure location and understand they will not
                be displayed again.
              </span>
            </label>

            <Button
              type="button"
              disabled={!acknowledged}
              onClick={handleDismissCodes}
              className="w-full min-h-[44px]"
            >
              <CheckCircle2 className="h-4 w-4" aria-hidden="true" />
              <span>I&apos;ve saved my recovery codes</span>
            </Button>
          </div>
        ) : (
          <form onSubmit={handleRequestRegenerate} noValidate className="space-y-4">
            {dismissNotice && (
              <Alert variant="success" title="Recovery codes updated">
                {dismissNotice}
              </Alert>
            )}

            <Alert variant="warning" title="Regenerating invalidates existing codes">
              Generating a new batch immediately revokes all previously unused recovery codes.
            </Alert>

            {formError && (
              <Alert
                variant={isCoolingDown ? "warning" : "error"}
                title={isCoolingDown ? "Temporarily rate limited" : "Regeneration failed"}
              >
                {isCoolingDown
                  ? `Too many attempts. Try again in ${remainingSeconds}s.`
                  : formError}
              </Alert>
            )}

            <div className="flex w-full flex-col gap-1.5">
              <label htmlFor={passwordId} className="text-sm font-medium text-foreground">
                Current password
              </label>
              <div className="relative flex items-center">
                <input
                  id={passwordId}
                  name="recovery_current_password"
                  type={showPassword ? "text" : "password"}
                  autoComplete="current-password"
                  value={currentPassword}
                  disabled={isSubmitting}
                  aria-invalid={passwordError ? true : undefined}
                  aria-describedby={passwordError ? passwordErrorId : undefined}
                  placeholder="Enter current password"
                  onChange={(event) => {
                    setCurrentPassword(event.target.value);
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
                  aria-label={showPassword ? "Hide recovery password" : "Show recovery password"}
                  className="absolute right-0.5 inline-flex h-10 w-10 items-center justify-center rounded-md text-foreground-secondary transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:pointer-events-none disabled:opacity-50"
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

            <OtpCodeInput
              label="Authenticator code for recovery reset"
              hint="Enter a fresh 6-digit code from your authenticator app."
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
              variant="destructive"
              disabled={isSubmitting || isCoolingDown}
              className="w-full min-h-[44px]"
            >
              {isSubmitting ? (
                <>
                  <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                  <span>Regenerating…</span>
                </>
              ) : isCoolingDown ? (
                <span>Try again in {remainingSeconds}s</span>
              ) : (
                <>
                  <RefreshCw className="h-4 w-4" aria-hidden="true" />
                  <span>Regenerate Recovery Codes</span>
                </>
              )}
            </Button>
          </form>
        )}
      </CardContent>

      <ConfirmDialog
        open={confirmOpen}
        title="Replace all recovery codes?"
        description="Confirming will permanently invalidate every unused recovery code and issue 10 new single-use codes shown once."
        confirmLabel="Replace recovery codes"
        variant="danger"
        isBusy={isSubmitting}
        onConfirm={() => {
          void handleConfirmedRegenerate();
        }}
        onCancel={() => setConfirmOpen(false)}
      >
        <div className="flex items-start gap-2 rounded-lg border border-border bg-surface-secondary p-3 text-xs text-foreground-secondary">
          <ShieldAlert
            className="mt-0.5 h-4 w-4 shrink-0 text-[var(--vf-warning-fg)]"
            aria-hidden="true"
          />
          <span>Make sure you can save or download the replacement codes immediately.</span>
        </div>
      </ConfirmDialog>
    </Card>
  );
}
