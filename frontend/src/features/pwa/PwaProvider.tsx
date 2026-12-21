import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  type BeforeInstallPromptEvent,
  PwaContext,
  type PwaContextValue,
} from "@/features/pwa/PwaContext";
import { detectInstallPlatform, isStandaloneDisplayMode } from "@/lib/pwaPolicy";

export interface PwaProviderProps {
  readonly children: ReactNode;
  /**
   * Defaults to `import.meta.env.PROD` so the service worker is registered ONLY
   * in production builds (never in Vite development). Injectable for tests.
   */
  readonly enableServiceWorker?: boolean;
  readonly onReload?: () => void;
}

function getInitialOnline(): boolean {
  return typeof navigator === "undefined" ? true : navigator.onLine !== false;
}

function defaultReload(): void {
  if (typeof window !== "undefined") {
    window.location.reload();
  }
}

export function PwaProvider({
  children,
  enableServiceWorker = import.meta.env.PROD,
  onReload = defaultReload,
}: PwaProviderProps) {
  const [isInstalled, setIsInstalled] = useState<boolean>(() => isStandaloneDisplayMode());
  const [deferredPrompt, setDeferredPrompt] = useState<BeforeInstallPromptEvent | null>(null);
  const [isPromptingInstall, setIsPromptingInstall] = useState(false);
  const [installOutcome, setInstallOutcome] = useState<"accepted" | "dismissed" | null>(null);

  const [waitingWorker, setWaitingWorker] = useState<ServiceWorker | null>(null);
  const [updateDismissed, setUpdateDismissed] = useState(false);
  const [isApplyingUpdate, setIsApplyingUpdate] = useState(false);
  const [sensitiveFlowCount, setSensitiveFlowCount] = useState(0);

  const [isOnline, setIsOnline] = useState<boolean>(getInitialOnline);
  const [justReconnected, setJustReconnected] = useState(false);

  const wasOfflineRef = useRef(!getInitialOnline());
  const reconnectTimerRef = useRef<ReturnType<typeof globalThis.setTimeout> | null>(null);
  const userRequestedReloadRef = useRef(false);
  const sensitiveFlowCountRef = useRef(0);
  const onReloadRef = useRef(onReload);

  useEffect(() => {
    onReloadRef.current = onReload;
  }, [onReload]);

  // Listen to browser install prompt, installation completion, and display-mode changes.
  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }

    const handleBeforeInstallPrompt = (event: Event) => {
      event.preventDefault();
      setDeferredPrompt(event as BeforeInstallPromptEvent);
    };

    const handleAppInstalled = () => {
      setIsInstalled(true);
      setDeferredPrompt(null);
      setInstallOutcome("accepted");
    };

    window.addEventListener("beforeinstallprompt", handleBeforeInstallPrompt);
    window.addEventListener("appinstalled", handleAppInstalled);

    const mediaQuery =
      typeof window.matchMedia === "function"
        ? window.matchMedia("(display-mode: standalone)")
        : null;
    const handleDisplayModeChange = (event: MediaQueryListEvent) => {
      if (event.matches) {
        setIsInstalled(true);
        setDeferredPrompt(null);
      }
    };
    mediaQuery?.addEventListener?.("change", handleDisplayModeChange);

    return () => {
      window.removeEventListener("beforeinstallprompt", handleBeforeInstallPrompt);
      window.removeEventListener("appinstalled", handleAppInstalled);
      mediaQuery?.removeEventListener?.("change", handleDisplayModeChange);
    };
  }, []);

  // Track offline/online transitions for crisp mobile connectivity indicators.
  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }

    const handleOffline = () => {
      wasOfflineRef.current = true;
      setIsOnline(false);
      setJustReconnected(false);
      if (reconnectTimerRef.current !== null) {
        globalThis.clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
    };

    const handleOnline = () => {
      setIsOnline(true);
      if (wasOfflineRef.current) {
        wasOfflineRef.current = false;
        setJustReconnected(true);
        if (reconnectTimerRef.current !== null) {
          globalThis.clearTimeout(reconnectTimerRef.current);
        }
        reconnectTimerRef.current = globalThis.setTimeout(() => {
          setJustReconnected(false);
          reconnectTimerRef.current = null;
        }, 4000);
      }
    };

    window.addEventListener("offline", handleOffline);
    window.addEventListener("online", handleOnline);

    return () => {
      window.removeEventListener("offline", handleOffline);
      window.removeEventListener("online", handleOnline);
      if (reconnectTimerRef.current !== null) {
        globalThis.clearTimeout(reconnectTimerRef.current);
      }
    };
  }, []);

  // Register production-only service worker with controlled, non-disruptive update flow.
  useEffect(() => {
    const serviceWorkerContainer =
      typeof navigator !== "undefined" ? navigator.serviceWorker : undefined;
    if (!enableServiceWorker || !serviceWorkerContainer) {
      return;
    }

    let cancelled = false;
    let registrationRef: ServiceWorkerRegistration | null = null;
    let cleanupInstalling: (() => void) | null = null;

    const handleControllerChange = () => {
      // Only reload when the administrator explicitly accepted an update and no sensitive flow is active.
      if (userRequestedReloadRef.current && sensitiveFlowCountRef.current === 0) {
        userRequestedReloadRef.current = false;
        onReloadRef.current();
      }
    };

    serviceWorkerContainer.addEventListener("controllerchange", handleControllerChange);

    const handleUpdateFound = () => {
      const installing = registrationRef?.installing;
      if (!installing) return;
      cleanupInstalling?.();
      const onStateChange = () => {
        if (!cancelled && installing.state === "installed" && serviceWorkerContainer.controller) {
          setWaitingWorker(installing);
          setUpdateDismissed(false);
        }
      };
      installing.addEventListener("statechange", onStateChange);
      cleanupInstalling = () => installing.removeEventListener("statechange", onStateChange);
    };

    serviceWorkerContainer
      .register("/sw.js", { scope: "/", updateViaCache: "none" })
      .then((registration) => {
        if (cancelled) return;
        registrationRef = registration;
        if (registration.waiting && serviceWorkerContainer.controller) {
          setWaitingWorker(registration.waiting);
          setUpdateDismissed(false);
        }
        registration.addEventListener("updatefound", handleUpdateFound);
      })
      .catch(() => {
        // Service worker registration failure must never disrupt app functionality.
      });

    return () => {
      cancelled = true;
      cleanupInstalling?.();
      registrationRef?.removeEventListener("updatefound", handleUpdateFound);
      serviceWorkerContainer.removeEventListener("controllerchange", handleControllerChange);
    };
  }, [enableServiceWorker]);

  const promptInstall = useCallback(async (): Promise<"accepted" | "dismissed" | "unavailable"> => {
    if (!deferredPrompt || isInstalled) {
      return "unavailable";
    }

    setIsPromptingInstall(true);
    try {
      await deferredPrompt.prompt();
      const choice = await deferredPrompt.userChoice;
      setInstallOutcome(choice.outcome);
      if (choice.outcome === "accepted") {
        setIsInstalled(true);
      }
      setDeferredPrompt(null);
      return choice.outcome;
    } catch {
      return "unavailable";
    } finally {
      setIsPromptingInstall(false);
    }
  }, [deferredPrompt, isInstalled]);

  const registerSensitiveFlow = useCallback(() => {
    sensitiveFlowCountRef.current += 1;
    setSensitiveFlowCount(sensitiveFlowCountRef.current);
    let released = false;
    return () => {
      if (released) {
        return;
      }
      released = true;
      sensitiveFlowCountRef.current = Math.max(0, sensitiveFlowCountRef.current - 1);
      setSensitiveFlowCount(sensitiveFlowCountRef.current);
    };
  }, []);

  const applyUpdate = useCallback(() => {
    if (!waitingWorker || isApplyingUpdate || sensitiveFlowCountRef.current > 0) {
      return;
    }
    setIsApplyingUpdate(true);
    userRequestedReloadRef.current = true;
    waitingWorker.postMessage({ type: "SKIP_WAITING" });
  }, [isApplyingUpdate, waitingWorker]);

  const dismissUpdate = useCallback(() => {
    setUpdateDismissed(true);
  }, []);

  const installPlatform = useMemo(() => detectInstallPlatform(), []);

  const value = useMemo<PwaContextValue>(
    () => ({
      isInstalled,
      canPromptInstall: !isInstalled && deferredPrompt !== null,
      installPlatform,
      isPromptingInstall,
      installOutcome,
      promptInstall,
      updateAvailable: waitingWorker !== null && !updateDismissed,
      isApplyingUpdate,
      applyUpdate,
      dismissUpdate,
      isSensitiveFlowActive: sensitiveFlowCount > 0,
      registerSensitiveFlow,
      isOnline,
      justReconnected,
    }),
    [
      applyUpdate,
      deferredPrompt,
      dismissUpdate,
      installOutcome,
      installPlatform,
      isApplyingUpdate,
      isInstalled,
      isOnline,
      isPromptingInstall,
      justReconnected,
      promptInstall,
      registerSensitiveFlow,
      sensitiveFlowCount,
      updateDismissed,
      waitingWorker,
    ],
  );

  return <PwaContext.Provider value={value}>{children}</PwaContext.Provider>;
}
