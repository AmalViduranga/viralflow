import { useContext, useEffect } from "react";

import { PwaContext, type PwaContextValue } from "@/features/pwa/PwaContext";

const FALLBACK_PWA_VALUE: PwaContextValue = {
  isInstalled: false,
  canPromptInstall: false,
  installPlatform: "other",
  isPromptingInstall: false,
  installOutcome: null,
  promptInstall: async () => "unavailable",
  updateAvailable: false,
  isApplyingUpdate: false,
  applyUpdate: () => undefined,
  dismissUpdate: () => undefined,
  isSensitiveFlowActive: false,
  registerSensitiveFlow: () => () => undefined,
  isOnline: true,
  justReconnected: false,
};

/**
 * Access PWA installation, service worker update, and connectivity state.
 * Falls back safely when components are rendered outside PwaProvider in unit tests.
 */
export function usePwa(): PwaContextValue {
  return useContext(PwaContext) ?? FALLBACK_PWA_VALUE;
}

/**
 * Suppresses PWA update banners and reload activation while a sensitive
 * security workflow (login, MFA, password change, recovery-code regeneration
 * or one-time display) is active.
 */
export function useSensitivePwaLock(active: boolean): void {
  const ctx = useContext(PwaContext);

  useEffect(() => {
    if (!active || !ctx) {
      return;
    }
    return ctx.registerSensitiveFlow();
  }, [active, ctx]);
}
