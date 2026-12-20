import { Lock, RefreshCw } from "lucide-react";
import { Navigate, useLocation } from "react-router";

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
import { useAuth } from "@/hooks/useAuth";
import { sanitizeRedirectPath } from "@/lib/redirects";

export function LoginPage() {
  const { status, error, isBusy, retryAuthCheck } = useAuth();
  const location = useLocation();
  const redirectState = (location.state as AuthRedirectState | null) ?? null;

  if (status === "initializing") {
    return <AuthLoadingScreen />;
  }

  if (status === "authenticated") {
    const destination = sanitizeRedirectPath(redirectState?.from, ROUTES.OVERVIEW);
    return <Navigate to={destination} replace />;
  }

  const isExpired = status === "session_expired" || redirectState?.reason === "session_expired";
  const isUnavailable = status === "backend_unavailable";
  const isMfaPending = status === "mfa_challenge_pending";

  return (
    <div className="grid min-h-screen grid-cols-1 bg-background text-foreground lg:grid-cols-2">
      <section
        aria-label="ViralFlow brand introduction"
        className="relative hidden flex-col justify-between overflow-hidden border-r border-border bg-gradient-to-br from-[#211635] via-[#17122B] to-[#0E0E13] p-12 text-[#F3F3FA] lg:flex"
      >
        <Logo variant="wordmark" size="lg" />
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

        <main className="mx-auto flex w-full max-w-md flex-1 flex-col justify-center py-10">
          <Card>
            <CardHeader>
              <div className="mb-2 flex items-center justify-between">
                <span className="inline-flex h-10 w-10 items-center justify-center rounded-xl bg-accent-surface text-accent">
                  <Lock className="h-5 w-5" aria-hidden="true" />
                </span>
                <Badge variant="accent">Administrator Access</Badge>
              </div>
              <h1 className="font-display text-2xl font-semibold tracking-tight text-foreground">
                Sign in to ViralFlow
              </h1>
              <CardDescription>
                Private studio access requires administrator credentials and two-factor
                verification.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              {isExpired && (
                <Alert variant="warning" title="Session expired">
                  Your previous session ended. Sign in again to return to your workspace.
                </Alert>
              )}

              {isMfaPending && (
                <Alert variant="info" title="Two-factor verification required">
                  Complete authenticator verification to finish signing in.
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

              {!isUnavailable && (
                <Alert variant="info" title="Interactive sign-in coming next">
                  Session protection is active. Interactive email, password, and authenticator
                  verification forms will appear here shortly.
                </Alert>
              )}
            </CardContent>
          </Card>
        </main>
      </div>
    </div>
  );
}
