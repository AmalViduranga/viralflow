import { RefreshCw, ShieldAlert } from "lucide-react";
import { Navigate, Outlet, useLocation } from "react-router";

import { ROUTES } from "@/app/routes";
import {
  Alert,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  Logo,
  Skeleton,
  ThemeToggle,
} from "@/components/ui";
import { useAuth } from "@/hooks/useAuth";
import { sanitizeRedirectPath } from "@/lib/redirects";

export interface AuthRedirectState {
  from?: string;
  reason?: "unauthenticated" | "session_expired" | "mfa_challenge_pending";
}

export function AuthLoadingScreen() {
  return (
    <main
      className="flex min-h-screen flex-col items-center justify-center bg-background px-4 py-12 text-foreground"
      aria-busy="true"
      aria-live="polite"
    >
      <div className="w-full max-w-sm space-y-6 text-center">
        <div className="flex justify-center">
          <Logo variant="wordmark" size="lg" />
        </div>
        <Card>
          <CardContent className="space-y-4 p-6">
            <div className="space-y-2">
              <p className="text-sm font-medium text-foreground">Checking your session</p>
              <p className="text-xs text-foreground-muted">
                Verifying your administrator credentials securely.
              </p>
            </div>
            <div className="space-y-2.5" aria-hidden="true">
              <Skeleton className="h-3 w-3/4 mx-auto" />
              <Skeleton className="h-3 w-1/2 mx-auto" />
            </div>
          </CardContent>
        </Card>
      </div>
    </main>
  );
}

export function BackendUnavailableScreen({
  message,
  onRetry,
  isRetrying,
}: {
  message: string;
  onRetry: () => void;
  isRetrying: boolean;
}) {
  return (
    <div className="flex min-h-screen flex-col bg-background px-4 py-6 text-foreground sm:px-8">
      <header className="mx-auto flex w-full max-w-md items-center justify-between">
        <Logo variant="wordmark" size="md" />
        <ThemeToggle />
      </header>
      <main className="mx-auto flex w-full max-w-md flex-1 flex-col justify-center py-10">
        <Card>
          <CardHeader>
            <div className="mb-2 inline-flex h-10 w-10 items-center justify-center rounded-xl bg-error/15 text-error">
              <ShieldAlert className="h-5 w-5" aria-hidden="true" />
            </div>
            <h1 className="font-display text-xl font-semibold tracking-tight text-foreground">
              Service temporarily unavailable
            </h1>
            <CardDescription>
              ViralFlow could not confirm your session with the server right now.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <Alert variant="error" title="Connection interrupted">
              {message}
            </Alert>
            <Button
              type="button"
              onClick={onRetry}
              disabled={isRetrying}
              className="w-full min-h-[44px]"
            >
              <RefreshCw
                className={isRetrying ? "h-4 w-4 animate-spin" : "h-4 w-4"}
                aria-hidden="true"
              />
              <span>{isRetrying ? "Retrying…" : "Try again"}</span>
            </Button>
          </CardContent>
        </Card>
      </main>
    </div>
  );
}

/**
 * Cookie-backed route guard protecting all administrator workspace views.
 * - Never renders protected content while checking authentication or when the backend is unavailable.
 * - Redirects unauthenticated visitors to /login with a validated internal return destination.
 */
export function AuthGuardBoundary() {
  const { status, error, isBusy, retryAuthCheck } = useAuth();
  const location = useLocation();

  if (status === "initializing") {
    return <AuthLoadingScreen />;
  }

  if (status === "backend_unavailable") {
    return (
      <BackendUnavailableScreen
        message={error?.message ?? "Unable to reach the ViralFlow service. Please try again."}
        onRetry={() => {
          void retryAuthCheck();
        }}
        isRetrying={isBusy}
      />
    );
  }

  if (status !== "authenticated") {
    const requestedPath = `${location.pathname}${location.search}${location.hash}`;
    const safeReturnPath = sanitizeRedirectPath(requestedPath, ROUTES.OVERVIEW);
    const redirectState: AuthRedirectState = {
      from: safeReturnPath,
      reason: status,
    };

    return <Navigate to={ROUTES.LOGIN} replace state={redirectState} />;
  }

  return <Outlet />;
}
