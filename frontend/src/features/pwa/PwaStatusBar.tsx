import { RefreshCw, Wifi, WifiOff } from "lucide-react";
import { useLocation } from "react-router";

import { Alert, Button } from "@/components/ui";
import { usePwa } from "@/hooks/usePwa";
import { isSensitiveUpdateRoute } from "@/lib/pwaPolicy";

/**
 * Non-intrusive connectivity and controlled app-update bar rendered inside AppShell.
 * Suppresses update prompts on sensitive routes (/login, /settings) and whenever an
 * active sensitive security workflow (login, MFA, password change, or recovery-code
 * regeneration/display) holds a lock so those flows are never interrupted by reloads.
 */
export function PwaStatusBar() {
  const location = useLocation();
  const {
    isOnline,
    justReconnected,
    updateAvailable,
    isApplyingUpdate,
    isSensitiveFlowActive,
    applyUpdate,
    dismissUpdate,
  } = usePwa();

  const showUpdateBanner =
    isOnline &&
    updateAvailable &&
    !isSensitiveFlowActive &&
    !isSensitiveUpdateRoute(location.pathname);

  if (isOnline && !justReconnected && !showUpdateBanner) {
    return null;
  }

  return (
    <div className="mx-auto flex w-full max-w-6xl flex-col gap-3 px-4 pt-4 sm:px-6 lg:px-8">
      {!isOnline && (
        <Alert variant="warning" title="Offline mode">
          <div className="flex items-center gap-2">
            <WifiOff className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>
              You are offline. Private dashboard data is never cached for offline viewing; live
              monitoring will resume when your connection returns.
            </span>
          </div>
        </Alert>
      )}

      {isOnline && justReconnected && (
        <Alert variant="success" title="Back online">
          <div className="flex items-center gap-2">
            <Wifi className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>Connection restored. Live session and health monitoring have resumed.</span>
          </div>
        </Alert>
      )}

      {showUpdateBanner && (
        <Alert variant="info" title="Update available">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <span>A newer version of ViralFlow is ready. Reload when convenient to update.</span>
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                variant="primary"
                size="sm"
                disabled={isApplyingUpdate}
                onClick={applyUpdate}
                className="min-h-[38px]"
              >
                <RefreshCw
                  className={isApplyingUpdate ? "h-3.5 w-3.5 animate-spin" : "h-3.5 w-3.5"}
                  aria-hidden="true"
                />
                <span>{isApplyingUpdate ? "Updating…" : "Update now"}</span>
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                disabled={isApplyingUpdate}
                onClick={dismissUpdate}
                className="min-h-[38px]"
              >
                Later
              </Button>
            </div>
          </div>
        </Alert>
      )}
    </div>
  );
}
