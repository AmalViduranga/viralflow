import { useContext } from "react";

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
