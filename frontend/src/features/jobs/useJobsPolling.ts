import { useEffect, useRef, useState } from "react";

export const ACTIVE_JOBS_POLL_INTERVAL_MS = 15_000;

export interface UseJobsPollingOptions {
  /**
   * True ONLY when eligible active jobs exist (`queued + running + cancel_requested > 0`).
   * Must exclude `retry_scheduled` so idle/backoff queues do not keep Neon compute active.
   */
  readonly hasEligibleActiveJobs: boolean;
  /** Disable polling during fatal errors, logout, or unauthenticated state. */
  readonly enabled?: boolean;
  /** Polling cadence while active jobs exist (default: 15,000 ms). */
  readonly intervalMs?: number;
  /** Async callback performing the non-extending background poll (`X-ViralFlow-Background-Poll: 1`). */
  readonly onPoll: () => Promise<void> | void;
}

export interface UseJobsPollingState {
  readonly isOnline: boolean;
  readonly isVisible: boolean;
  readonly isPollingActive: boolean;
  readonly statusLabel: string;
}

function readBrowserOnline(): boolean {
  return typeof navigator === "undefined" ? true : navigator.onLine;
}

function readDocumentVisible(): boolean {
  return typeof document === "undefined" ? true : document.visibilityState !== "hidden";
}

/**
 * Visibility-aware, Neon-safe adaptive polling hook for `/jobs` and `/jobs/:jobId`.
 *
 * Policy (Issue #49 owner-approved refinement):
 * - Polls every 15s ONLY while `hasEligibleActiveJobs` is true AND tab is visible AND online.
 * - Stops polling completely (zero background requests) when 0 eligible active jobs remain.
 * - Pauses immediately on `visibilitychange` (hidden) or `offline`.
 * - Prevents overlapping ticks and cleans up timers strictly on unmount / route change.
 */
export function useJobsPolling({
  hasEligibleActiveJobs,
  enabled = true,
  intervalMs = ACTIVE_JOBS_POLL_INTERVAL_MS,
  onPoll,
}: UseJobsPollingOptions): UseJobsPollingState {
  const [isOnline, setIsOnline] = useState<boolean>(readBrowserOnline);
  const [isVisible, setIsVisible] = useState<boolean>(readDocumentVisible);

  const onPollRef = useRef(onPoll);
  const inFlightRef = useRef(false);

  useEffect(() => {
    onPollRef.current = onPoll;
  }, [onPoll]);

  useEffect(() => {
    function handleOnline() {
      setIsOnline(true);
    }
    function handleOffline() {
      setIsOnline(false);
    }
    function handleVisibility() {
      setIsVisible(readDocumentVisible());
    }

    window.addEventListener("online", handleOnline);
    window.addEventListener("offline", handleOffline);
    document.addEventListener("visibilitychange", handleVisibility);

    return () => {
      window.removeEventListener("online", handleOnline);
      window.removeEventListener("offline", handleOffline);
      document.removeEventListener("visibilitychange", handleVisibility);
    };
  }, []);

  const isPollingActive =
    enabled && hasEligibleActiveJobs && isOnline && isVisible && intervalMs > 0;

  useEffect(() => {
    if (!isPollingActive) {
      return;
    }

    const timerId = window.setInterval(() => {
      if (inFlightRef.current || !readDocumentVisible() || !readBrowserOnline()) {
        return;
      }
      inFlightRef.current = true;
      Promise.resolve(onPollRef.current())
        .catch(() => {
          // Errors are handled by TanStack Query / callers; never create unhandled rejections.
        })
        .finally(() => {
          inFlightRef.current = false;
        });
    }, intervalMs);

    return () => {
      window.clearInterval(timerId);
    };
  }, [intervalMs, isPollingActive]);

  let statusLabel: string;
  if (!isOnline) {
    statusLabel = "Offline · paused";
  } else if (!isVisible) {
    statusLabel = "Tab hidden · paused";
  } else if (!enabled || !hasEligibleActiveJobs) {
    statusLabel = "Auto-refresh paused";
  } else {
    const sec = Math.max(1, Math.round(intervalMs / 1000));
    statusLabel = `Auto-refresh · ${sec}s`;
  }

  return {
    isOnline,
    isVisible,
    isPollingActive,
    statusLabel,
  };
}
