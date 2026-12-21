import { Lock, RefreshCw, ShieldCheck } from "lucide-react";
import { useCallback, useState } from "react";
import { Navigate, useLocation, useNavigate } from "react-router";

import { ROUTES } from "@/app/routes";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  Logo,
  ThemeToggle,
} from "@/components/ui";
import { AuthLoadingScreen, type AuthRedirectState } from "@/features/auth/AuthGuardBoundary";
import { LoginForm } from "@/features/auth/LoginForm";
import { MfaEnrollmentFlow } from "@/features/auth/MfaEnrollmentFlow";
import { MfaVerificationFlow } from "@/features/auth/MfaVerificationFlow";
import { useAuth } from "@/hooks/useAuth";
import { useSensitivePwaLock } from "@/hooks/usePwa";
import { sanitizeRedirectPath } from "@/lib/redirects";

export function LoginPage() {
  useSensitivePwaLock(true);

  const {
    status,
    pendingChallenge,
    error,
    isBusy,
    retryAuthCheck,
    setMfaChallengePending,
    clearMfaChallenge,
    completeAuthentication,
  } = useAuth();

  const location = useLocation();
  const navigate = useNavigate();
  const redirectState = (location.state as AuthRedirectState | null) ?? null;
  const destination = sanitizeRedirectPath(redirectState?.from, ROUTES.OVERVIEW);

  // Prevents premature automatic redirect while one-time recovery codes await acknowledgment.
  const [holdingForRecoveryAck, setHoldingForRecoveryAck] = useState(false);

  const handleMfaComplete = useCallback(async () => {
    await completeAuthentication();
    navigate(destination, { replace: true });
  }, [completeAuthentication, destination, navigate]);

  const handleCancelChallenge = useCallback(() => {
    setHoldingForRecoveryAck(false);
    clearMfaChallenge();
  }, [clearMfaChallenge]);

  if (status === "initializing") {
    return <AuthLoadingScreen />;
  }

  if (status === "authenticated" && !holdingForRecoveryAck) {
    return <Navigate to={destination} replace />;
  }

  const isExpired = status === "session_expired" || redirectState?.reason === "session_expired";
  const isUnavailable = status === "backend_unavailable";
  const isEnrollmentFlow =
    holdingForRecoveryAck ||
    (status === "mfa_challenge_pending" && pendingChallenge?.status === "mfa_enrollment_required");
  const isVerificationFlow =
    !isEnrollmentFlow &&
    status === "mfa_challenge_pending" &&
    pendingChallenge?.status === "mfa_required";

  const heading = isEnrollmentFlow
    ? holdingForRecoveryAck
      ? "Save recovery codes"
      : "Set up two-factor authentication"
    : isVerificationFlow
      ? "Two-factor verification"
      : "Sign in to ViralFlow";

  const description = isEnrollmentFlow
    ? holdingForRecoveryAck
      ? "Store these single-use backup codes before entering your studio."
      : "Two-factor authentication is required to protect your administrator workspace."
    : isVerificationFlow
      ? "Enter your authenticator code or a single-use recovery code to finish signing in."
      : "Private studio access requires administrator credentials and two-factor verification.";

  const badgeText = isEnrollmentFlow
    ? holdingForRecoveryAck
      ? "Action Required"
      : "Step 2 of 2 · Setup"
    : isVerificationFlow
      ? "Step 2 of 2 · MFA"
      : "Administrator Access";

  return (
    <div className="grid min-h-[100dvh] grid-cols-1 bg-background text-foreground lg:grid-cols-2">
      <section
        aria-label="ViralFlow brand introduction"
        className="relative hidden flex-col justify-between overflow-hidden border-r border-border bg-gradient-to-br from-[#211635] via-[#17122B] to-[#0E0E13] p-12 text-[#F3F3FA] lg:flex"
      >
        <Logo variant="wordmark" size="lg" className="[&>span]:text-[#F3F3FA]" />
        <div className="max-w-md space-y-4">
          <Badge variant="accent">Private Administrator Studio</Badge>
          <h2 className="font-display text-4xl font-semibold leading-tight tracking-tight text-white">
            One studio. <span className="text-[#B89AFF]">Every short.</span>
          </h2>
          <p className="text-sm leading-relaxed text-[#C9BEDF]">
            Manage editorial channels, publishing schedules, and automated video operations from a
            single hardened workspace.
          </p>
        </div>
        <p className="text-xs text-[#A0A0B2]">
          Protected by two-factor authentication and encrypted server-side sessions.
        </p>
      </section>

      <div className="flex flex-col px-4 py-6 sm:px-8">
        <header className="mx-auto flex w-full max-w-md items-center justify-between gap-3">
          <div className="lg:invisible">
            <Logo variant="wordmark" size="md" />
          </div>
          <ThemeToggle />
        </header>

        <main className="mx-auto flex w-full max-w-md flex-1 flex-col justify-center py-8 sm:py-10">
          <Card>
            <CardHeader>
              <div className="mb-2 flex items-center justify-between gap-2">
                <span className="inline-flex h-10 w-10 items-center justify-center rounded-xl bg-accent-surface text-accent">
                  {isEnrollmentFlow || isVerificationFlow ? (
                    <ShieldCheck className="h-5 w-5" aria-hidden="true" />
                  ) : (
                    <Lock className="h-5 w-5" aria-hidden="true" />
                  )}
                </span>
                <Badge variant={holdingForRecoveryAck ? "warning" : "accent"}>{badgeText}</Badge>
              </div>
              <h1 className="font-display text-2xl font-semibold tracking-tight text-foreground">
                {heading}
              </h1>
              <CardDescription>{description}</CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              {isEnrollmentFlow && (
                <MfaEnrollmentFlow
                  challengeExpiresAt={pendingChallenge?.challengeExpiresAt ?? ""}
                  onRecoveryPhaseChange={setHoldingForRecoveryAck}
                  onComplete={handleMfaComplete}
                  onCancel={handleCancelChallenge}
                />
              )}

              {isVerificationFlow && pendingChallenge && (
                <MfaVerificationFlow
                  challengeExpiresAt={pendingChallenge.challengeExpiresAt}
                  onVerified={handleMfaComplete}
                  onCancel={handleCancelChallenge}
                />
              )}

              {!isEnrollmentFlow && !isVerificationFlow && (
                <>
                  {isExpired && (
                    <Alert variant="warning" title="Session expired">
                      Your previous session ended. Sign in again to return to your workspace.
                    </Alert>
                  )}

                  {isUnavailable && (
                    <div className="space-y-3">
                      <Alert variant="error" title="Service unavailable">
                        {error?.message ?? "Unable to reach the authentication service right now."}
                      </Alert>
                      <Button
                        type="button"
                        variant="secondary"
                        onClick={() => {
                          void retryAuthCheck();
                        }}
                        disabled={isBusy}
                        className="w-full min-h-[44px]"
                      >
                        <RefreshCw
                          className={isBusy ? "h-4 w-4 animate-spin" : "h-4 w-4"}
                          aria-hidden="true"
                        />
                        <span>{isBusy ? "Checking connection…" : "Retry connection"}</span>
                      </Button>
                    </div>
                  )}

                  {!isUnavailable && <LoginForm onChallengeCreated={setMfaChallengePending} />}
                </>
              )}
            </CardContent>
          </Card>
        </main>
      </div>
    </div>
  );
}
