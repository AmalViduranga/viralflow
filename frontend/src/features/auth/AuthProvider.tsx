import { useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";

import { AUTH_QUERY_KEYS } from "@/app/queryClient";
import { AuthContext, type AuthContextValue } from "@/features/auth/AuthContext";
import {
  ApiError,
  isApiError,
  isAuthFailureError,
  isBackendUnavailableError,
  isSessionExpiredError,
} from "@/services/apiError";
import { authApi as defaultAuthApi, type AuthApiClient } from "@/services/authApi";
import type {
  AdminProfile,
  AuthStatus,
  CurrentSession,
  LoginChallengeResponse,
  PendingMfaChallenge,
} from "@/types/auth";

export const DEFAULT_SESSION_POLL_INTERVAL_MS = 60_000;

export interface AuthProviderProps {
  children: ReactNode;
  api?: AuthApiClient;
  pollIntervalMs?: number;
}

interface AuthState {
  status: AuthStatus;
  user: AdminProfile | null;
  session: CurrentSession | null;
  pendingChallenge: PendingMfaChallenge | null;
  error: ApiError | null;
  isBackendDegraded: boolean;
  isBusy: boolean;
}

const INITIAL_AUTH_STATE: AuthState = {
  status: "initializing",
  user: null,
  session: null,
  pendingChallenge: null,
  error: null,
  isBackendDegraded: false,
  isBusy: false,
};

function isDocumentHidden(): boolean {
  return typeof document !== "undefined" && document.visibilityState === "hidden";
}

function toSafeApiError(error: unknown): ApiError {
  if (isApiError(error)) {
    return error;
  }
  return new ApiError({
    status: 0,
    code: "network_error",
    message: "Unable to verify authentication status. Please try again.",
    isNetworkError: true,
  });
}

export function AuthProvider({
  children,
  api = defaultAuthApi,
  pollIntervalMs = DEFAULT_SESSION_POLL_INTERVAL_MS,
}: AuthProviderProps) {
  const queryClient = useQueryClient();
  const [state, setState] = useState<AuthState>(INITIAL_AUTH_STATE);

  const mountedRef = useRef(true);
  const statusRef = useRef<AuthStatus>(state.status);
  const transitionVersionRef = useRef(0);
  const inFlightHydrationRef = useRef<Promise<void> | null>(null);
  const inFlightPollRef = useRef<Promise<void> | null>(null);

  useEffect(() => {
    statusRef.current = state.status;
  }, [state.status]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const clearPrivateCacheAndCsrf = useCallback(() => {
    api.invalidateCsrf();
    queryClient.clear();
  }, [api, queryClient]);

  const transitionToUnauthenticated = useCallback(
    (nextStatus: "unauthenticated" | "session_expired", error: ApiError | null = null) => {
      transitionVersionRef.current += 1;
      clearPrivateCacheAndCsrf();
      if (!mountedRef.current) {
        return;
      }
      setState({
        status: nextStatus,
        user: null,
        session: null,
        pendingChallenge: null,
        error,
        isBackendDegraded: false,
        isBusy: false,
      });
    },
    [clearPrivateCacheAndCsrf],
  );

  const runHydration = useCallback(
    (options?: { force?: boolean }): Promise<void> => {
      if (inFlightHydrationRef.current && !options?.force) {
        return inFlightHydrationRef.current;
      }

      const version = ++transitionVersionRef.current;

      if (options?.force && mountedRef.current) {
        setState((prev) => ({
          ...prev,
          status: "initializing",
          error: null,
          isBackendDegraded: false,
        }));
      }

      const task = (async () => {
        try {
          // Check session first via the server-classified non-extending route so
          // unauthenticated visitors trigger only one lightweight request.
          const currentSession = await queryClient.fetchQuery({
            queryKey: AUTH_QUERY_KEYS.session,
            queryFn: ({ signal }) => api.getCurrentSession({ signal, backgroundPoll: true }),
          });

          if (version !== transitionVersionRef.current) {
            return;
          }

          const profile = await queryClient.fetchQuery({
            queryKey: AUTH_QUERY_KEYS.me,
            queryFn: ({ signal }) => api.getMe(signal),
          });

          if (version !== transitionVersionRef.current || !mountedRef.current) {
            return;
          }

          setState({
            status: "authenticated",
            user: profile,
            session: currentSession,
            pendingChallenge: null,
            error: null,
            isBackendDegraded: false,
            isBusy: false,
          });
        } catch (rawError) {
          if (version !== transitionVersionRef.current) {
            return;
          }

          if (rawError instanceof DOMException && rawError.name === "AbortError") {
            return;
          }

          const apiError = toSafeApiError(rawError);

          if (isAuthFailureError(apiError)) {
            const nextStatus = isSessionExpiredError(apiError)
              ? "session_expired"
              : "unauthenticated";
            clearPrivateCacheAndCsrf();
            if (mountedRef.current) {
              setState({
                status: nextStatus,
                user: null,
                session: null,
                pendingChallenge: null,
                error: nextStatus === "session_expired" ? apiError : null,
                isBackendDegraded: false,
                isBusy: false,
              });
            }
            return;
          }

          if (
            isBackendUnavailableError(apiError) ||
            apiError.status >= 500 ||
            apiError.status === 0
          ) {
            if (mountedRef.current) {
              setState({
                status: "backend_unavailable",
                user: null,
                session: null,
                pendingChallenge: null,
                error: apiError,
                isBackendDegraded: true,
                isBusy: false,
              });
            }
            return;
          }

          // Any other unexpected 4xx on hydration fails closed without authenticating.
          clearPrivateCacheAndCsrf();
          if (mountedRef.current) {
            setState({
              status: "unauthenticated",
              user: null,
              session: null,
              pendingChallenge: null,
              error: apiError,
              isBackendDegraded: false,
              isBusy: false,
            });
          }
        }
      })().finally(() => {
        if (inFlightHydrationRef.current === task) {
          inFlightHydrationRef.current = null;
        }
      });

      inFlightHydrationRef.current = task;
      return task;
    },
    [api, clearPrivateCacheAndCsrf, queryClient],
  );

  // Initial cookie-based session hydration. Reuses in-flight hydration across StrictMode remounts.
  useEffect(() => {
    void runHydration();
  }, [runHydration]);

  const revalidateSession = useCallback((): Promise<void> => {
    if (statusRef.current !== "authenticated") {
      return Promise.resolve();
    }

    if (inFlightPollRef.current) {
      return inFlightPollRef.current;
    }

    const version = transitionVersionRef.current;

    const task = (async () => {
      try {
        // Strictly calls the server-classified non-extending GET /auth/session route.
        const freshSession = await api.getCurrentSession({ backgroundPoll: true });

        if (version !== transitionVersionRef.current || !mountedRef.current) {
          return;
        }

        queryClient.setQueryData(AUTH_QUERY_KEYS.session, freshSession);
        setState((prev) => {
          if (prev.status !== "authenticated") {
            return prev;
          }
          return {
            ...prev,
            session: freshSession,
            error: null,
            isBackendDegraded: false,
          };
        });
      } catch (rawError) {
        if (version !== transitionVersionRef.current || !mountedRef.current) {
          return;
        }

        if (rawError instanceof DOMException && rawError.name === "AbortError") {
          return;
        }

        const apiError = toSafeApiError(rawError);

        if (isAuthFailureError(apiError)) {
          transitionToUnauthenticated("session_expired", apiError);
          return;
        }

        // Never treat network failures, timeouts, or 503 responses as proof of logout.
        if (isBackendUnavailableError(apiError) || apiError.status === 429) {
          setState((prev) => {
            if (prev.status !== "authenticated") {
              return prev;
            }
            return {
              ...prev,
              error: apiError,
              isBackendDegraded: true,
            };
          });
        }
      }
    })().finally(() => {
      if (inFlightPollRef.current === task) {
        inFlightPollRef.current = null;
      }
    });

    inFlightPollRef.current = task;
    return task;
  }, [api, queryClient, transitionToUnauthenticated]);

  // Non-extending session polling: pauses in hidden/offline tabs and revalidates upon returning or reconnecting.
  useEffect(() => {
    if (state.status !== "authenticated" || pollIntervalMs <= 0) {
      return;
    }

    let intervalId: ReturnType<typeof globalThis.setInterval> | null = null;

    const isOffline = () => typeof navigator !== "undefined" && navigator.onLine === false;

    const stopPolling = () => {
      if (intervalId !== null) {
        globalThis.clearInterval(intervalId);
        intervalId = null;
      }
    };

    const startPolling = () => {
      stopPolling();
      if (isDocumentHidden() || isOffline()) {
        return;
      }
      intervalId = globalThis.setInterval(() => {
        if (!isDocumentHidden() && !isOffline()) {
          void revalidateSession();
        }
      }, pollIntervalMs);
    };

    const handleVisibilityChange = () => {
      if (isDocumentHidden()) {
        stopPolling();
      } else {
        if (!isOffline()) {
          void revalidateSession();
        }
        startPolling();
      }
    };

    const handleOffline = () => {
      stopPolling();
    };

    const handleOnline = () => {
      if (!isDocumentHidden()) {
        void revalidateSession();
        startPolling();
      }
    };

    startPolling();
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", handleVisibilityChange);
    }
    if (typeof window !== "undefined") {
      window.addEventListener("offline", handleOffline);
      window.addEventListener("online", handleOnline);
    }

    return () => {
      stopPolling();
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", handleVisibilityChange);
      }
      if (typeof window !== "undefined") {
        window.removeEventListener("offline", handleOffline);
        window.removeEventListener("online", handleOnline);
      }
    };
  }, [pollIntervalMs, revalidateSession, state.status]);

  const retryAuthCheck = useCallback(async () => {
    await runHydration({ force: true });
  }, [runHydration]);

  const completeAuthentication = useCallback(async () => {
    api.invalidateCsrf();
    await runHydration({ force: true });
  }, [api, runHydration]);

  const setMfaChallengePending = useCallback(
    (challenge: LoginChallengeResponse) => {
      transitionVersionRef.current += 1;
      queryClient.clear();
      if (!mountedRef.current) {
        return;
      }
      setState({
        status: "mfa_challenge_pending",
        user: null,
        session: null,
        pendingChallenge: {
          status: challenge.status,
          challengeExpiresAt: challenge.challenge_expires_at,
        },
        error: null,
        isBackendDegraded: false,
        isBusy: false,
      });
    },
    [queryClient],
  );

  const clearMfaChallenge = useCallback(() => {
    transitionVersionRef.current += 1;
    api.invalidateCsrf();
    if (!mountedRef.current) {
      return;
    }
    setState((prev) => {
      if (prev.status !== "mfa_challenge_pending") {
        return prev;
      }
      return {
        ...prev,
        status: "unauthenticated",
        pendingChallenge: null,
        error: null,
      };
    });
  }, [api]);

  const handleUnauthorized = useCallback(
    (error?: ApiError) => {
      const nextStatus =
        statusRef.current === "authenticated" || isSessionExpiredError(error)
          ? "session_expired"
          : "unauthenticated";
      transitionToUnauthenticated(nextStatus, error ?? null);
    },
    [transitionToUnauthenticated],
  );

  const clearAuthenticatedSession = useCallback(() => {
    transitionToUnauthenticated("unauthenticated", null);
  }, [transitionToUnauthenticated]);

  const refreshAccountState = useCallback(async () => {
    if (statusRef.current !== "authenticated") {
      return;
    }

    const version = transitionVersionRef.current;
    try {
      const [freshSession, freshProfile] = await Promise.all([
        api.getCurrentSession({ backgroundPoll: true }),
        api.getMe(),
      ]);

      if (version !== transitionVersionRef.current || !mountedRef.current) {
        return;
      }

      queryClient.setQueryData(AUTH_QUERY_KEYS.session, freshSession);
      queryClient.setQueryData(AUTH_QUERY_KEYS.me, freshProfile);
      setState((prev) => {
        if (prev.status !== "authenticated") {
          return prev;
        }
        return {
          ...prev,
          user: freshProfile,
          session: freshSession,
          error: null,
          isBackendDegraded: false,
        };
      });
    } catch (rawError) {
      if (version !== transitionVersionRef.current || !mountedRef.current) {
        return;
      }
      const apiError = toSafeApiError(rawError);
      if (isAuthFailureError(apiError)) {
        transitionToUnauthenticated("session_expired", apiError);
      }
    }
  }, [api, queryClient, transitionToUnauthenticated]);

  const performLogout = useCallback(
    async (scope: "current" | "all") => {
      if (mountedRef.current) {
        setState((prev) => ({ ...prev, isBusy: true, error: null }));
      }

      try {
        if (scope === "all") {
          await api.logoutAll();
        } else {
          await api.logout();
        }
        transitionToUnauthenticated("unauthenticated", null);
      } catch (rawError) {
        const apiError = toSafeApiError(rawError);
        // If server already considers the session expired/revoked, clear client state cleanly.
        if (isAuthFailureError(apiError)) {
          transitionToUnauthenticated("session_expired", apiError);
          return;
        }
        if (mountedRef.current) {
          setState((prev) => ({
            ...prev,
            isBusy: false,
            error: apiError,
          }));
        }
        throw apiError;
      }
    },
    [api, transitionToUnauthenticated],
  );

  const logout = useCallback(() => performLogout("current"), [performLogout]);
  const logoutAll = useCallback(() => performLogout("all"), [performLogout]);

  const value = useMemo<AuthContextValue>(
    () => ({
      api,
      status: state.status,
      user: state.user,
      session: state.session,
      pendingChallenge: state.pendingChallenge,
      error: state.error,
      isBackendDegraded: state.isBackendDegraded,
      isBusy: state.isBusy,
      retryAuthCheck,
      revalidateSession,
      refreshAccountState,
      clearAuthenticatedSession,
      logout,
      logoutAll,
      setMfaChallengePending,
      clearMfaChallenge,
      completeAuthentication,
      handleUnauthorized,
    }),
    [
      api,
      clearAuthenticatedSession,
      completeAuthentication,
      clearMfaChallenge,
      handleUnauthorized,
      logout,
      logoutAll,
      refreshAccountState,
      retryAuthCheck,
      revalidateSession,
      setMfaChallengePending,
      state.error,
      state.isBackendDegraded,
      state.isBusy,
      state.pendingChallenge,
      state.session,
      state.status,
      state.user,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}
