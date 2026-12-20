import { useQuery } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";

import { HEALTH_QUERY_KEYS } from "@/app/queryClient";
import { useAuth } from "@/hooks/useAuth";
import { healthApi as defaultHealthApi, type HealthApiClient } from "@/services/healthApi";
import type { SystemHealthSnapshot } from "@/types/health";

/**
 * Conservative 2-minute polling interval to avoid unnecessary Neon compute activity
 * while keeping dashboard status reasonably fresh during active monitoring.
 */
export const DEFAULT_HEALTH_POLL_INTERVAL_MS = 120_000;

export interface UseSystemHealthOptions {
  api?: HealthApiClient;
  pollIntervalMs?: number;
}

function getInitialOnline(): boolean {
  return typeof navigator === "undefined" ? true : navigator.onLine !== false;
}

function getInitialVisible(): boolean {
  return typeof document === "undefined" ? true : document.visibilityState !== "hidden";
}

export function useSystemHealth(options: UseSystemHealthOptions = {}) {
  const { api = defaultHealthApi, pollIntervalMs = DEFAULT_HEALTH_POLL_INTERVAL_MS } = options;
  const { revalidateSession } = useAuth();

  const [isOnline, setIsOnline] = useState<boolean>(getInitialOnline);
  const [isVisible, setIsVisible] = useState<boolean>(getInitialVisible);
  const [lastSuccessfulCheckAt, setLastSuccessfulCheckAt] = useState<string | null>(null);
  const refetchRef = useRef<(() => Promise<unknown>) | null>(null);

  const query = useQuery<SystemHealthSnapshot>({
    queryKey: HEALTH_QUERY_KEYS.snapshot,
    queryFn: async ({ signal }) => {
      const snapshot = await api.getSystemHealthSnapshot(signal);
      if (snapshot.isHealthyCheck) {
        setLastSuccessfulCheckAt(snapshot.checkedAt);
      }
      return snapshot;
    },
    enabled: isOnline && isVisible,
    refetchInterval: isOnline && isVisible && pollIntervalMs > 0 ? pollIntervalMs : false,
    refetchIntervalInBackground: false,
    staleTime: 30_000,
  });

  useEffect(() => {
    refetchRef.current = query.refetch;
  }, [query.refetch]);

  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }

    const handleOnline = () => {
      setIsOnline(true);
      if (document.visibilityState !== "hidden") {
        void refetchRef.current?.();
      }
    };
    const handleOffline = () => setIsOnline(false);
    const handleVisibilityChange = () => {
      setIsVisible(document.visibilityState !== "hidden");
    };

    window.addEventListener("online", handleOnline);
    window.addEventListener("offline", handleOffline);
    document.addEventListener("visibilitychange", handleVisibilityChange);

    return () => {
      window.removeEventListener("online", handleOnline);
      window.removeEventListener("offline", handleOffline);
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, []);

  const refresh = useCallback(async () => {
    if (!isOnline) {
      return;
    }
    // Revalidate session using the non-extending GET /api/v1/auth/session route alongside health.
    await Promise.allSettled([query.refetch(), revalidateSession()]);
  }, [isOnline, query, revalidateSession]);

  const effectiveSnapshot: SystemHealthSnapshot | undefined = !isOnline
    ? {
        overallStatus: "offline",
        apiStatus: "offline",
        databaseStatus: "offline",
        serviceName: query.data?.serviceName ?? null,
        serviceVersion: query.data?.serviceVersion ?? null,
        databaseDetail: "unknown",
        checkedAt: query.data?.checkedAt ?? new Date().toISOString(),
        isHealthyCheck: false,
        errorMessage: "You are offline. Automatic health checks are paused until you reconnect.",
      }
    : query.data;

  return {
    snapshot: effectiveSnapshot,
    isLoading: isOnline && query.isPending,
    isRefreshing: query.isFetching,
    isOnline,
    isVisible,
    lastSuccessfulCheckAt,
    pollIntervalMs,
    refresh,
  };
}
