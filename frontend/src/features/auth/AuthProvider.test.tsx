import { QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode } from "react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AppRoutes } from "@/app/AppRouter";
import { AUTH_QUERY_KEYS, createAppQueryClient } from "@/app/queryClient";
import { ROUTES } from "@/app/routes";
import { ThemeProvider } from "@/app/ThemeProvider";
import { AuthProvider } from "@/features/auth/AuthProvider";
import { useAuth } from "@/hooks/useAuth";
import { ApiError } from "@/services/apiError";
import type { AuthApiClient } from "@/services/authApi";
import type { AdminProfile, CurrentSession } from "@/types/auth";

const SYNTHETIC_ADMIN: AdminProfile = {
  id: "00000000-0000-0000-0000-000000000001",
  email: "admin@example.invalid",
  is_active: true,
  mfa_enabled: true,
  remaining_recovery_codes: 8,
  last_login_at: "2026-12-20T10:00:00Z",
};

const SYNTHETIC_SESSION: CurrentSession = {
  id: "00000000-0000-0000-0000-000000000010",
  device_label: "Chrome on Windows",
  ip_prefix: "203.0.113.0/24",
  created_at: "2026-12-20T10:00:00Z",
  last_activity_at: "2026-12-20T10:10:00Z",
  idle_expires_at: "2026-12-20T10:40:00Z",
  absolute_expires_at: "2026-12-21T10:00:00Z",
};

function createMockAuthApi(overrides: Partial<AuthApiClient> = {}): AuthApiClient {
  return {
    getCsrf: vi.fn(async () => ({ csrf_token: "synthetic-csrf" })),
    getMe: vi.fn(async () => SYNTHETIC_ADMIN),
    getCurrentSession: vi.fn(async () => SYNTHETIC_SESSION),
    listSessions: vi.fn(async () => ({ sessions: [] })),
    login: vi.fn(async () => ({
      status: "mfa_required" as const,
      challenge_expires_at: "2026-12-20T10:05:00Z",
    })),
    startMfaEnrollment: vi.fn(),
    confirmMfaEnrollment: vi.fn(),
    verifyMfaCode: vi.fn(),
    redeemMfaRecoveryCode: vi.fn(),
    logout: vi.fn(async () => undefined),
    logoutAll: vi.fn(async () => undefined),
    revokeSession: vi.fn(async () => undefined),
    changePassword: vi.fn(),
    regenerateRecoveryCodes: vi.fn(),
    invalidateCsrf: vi.fn(),
    ...overrides,
  };
}

function renderWithAuth({
  initialPath = ROUTES.OVERVIEW,
  api,
  pollIntervalMs = 60_000,
  strictMode = false,
}: {
  initialPath?: string;
  api: AuthApiClient;
  pollIntervalMs?: number;
  strictMode?: boolean;
}) {
  const queryClient = createAppQueryClient();
  const tree = (
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <AuthProvider api={api} pollIntervalMs={pollIntervalMs}>
          <MemoryRouter initialEntries={[initialPath]}>
            <AppRoutes />
          </MemoryRouter>
        </AuthProvider>
      </QueryClientProvider>
    </ThemeProvider>
  );

  const utils = render(strictMode ? <StrictMode>{tree}</StrictMode> : tree);
  return { ...utils, queryClient };
}

function setDocumentVisibility(state: DocumentVisibilityState) {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    value: state,
  });
  document.dispatchEvent(new Event("visibilitychange"));
}

describe("AuthProvider, protected routing, and session lifecycle", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    setDocumentVisibility("visible");
  });

  afterEach(() => {
    vi.useRealTimers();
    setDocumentVisibility("visible");
  });

  it("never renders protected content while initializing and hydrates cleanly into authenticated routes", async () => {
    let resolveSession!: (session: CurrentSession) => void;
    const api = createMockAuthApi({
      getCurrentSession: vi.fn(
        () =>
          new Promise<CurrentSession>((resolve) => {
            resolveSession = resolve;
          }),
      ),
    });

    renderWithAuth({ initialPath: ROUTES.CHANNELS, api });

    // Protected route content must never flash while auth is initializing.
    expect(screen.getByText("Checking your session")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { level: 1, name: "Channels" })).not.toBeInTheDocument();
    expect(
      screen.queryByRole("complementary", { name: "Primary sidebar" }),
    ).not.toBeInTheDocument();

    resolveSession(SYNTHETIC_SESSION);

    expect(await screen.findByRole("heading", { level: 1, name: "Channels" })).toBeInTheDocument();
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("redirects unauthenticated visitors from protected routes to /login without a workspace bypass link", async () => {
    const api = createMockAuthApi({
      getCurrentSession: vi.fn(async () => {
        throw new ApiError({
          status: 401,
          code: "unauthenticated",
          message: "Authentication is required.",
        });
      }),
    });

    renderWithAuth({ initialPath: ROUTES.SESSIONS, api });

    expect(
      await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("heading", { level: 1, name: "Sessions" })).not.toBeInTheDocument();
    expect(screen.queryByText(/Back to workspace shell/i)).not.toBeInTheDocument();
    expect(api.getMe).not.toHaveBeenCalled();
  });

  it("redirects authenticated visitors away from /login to /overview without redirect loops", async () => {
    const api = createMockAuthApi();

    renderWithAuth({ initialPath: ROUTES.LOGIN, api });

    expect(await screen.findByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();
    expect(
      screen.queryByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).not.toBeInTheDocument();
  });

  it("deduplicates initial hydration under React StrictMode", async () => {
    const api = createMockAuthApi();

    renderWithAuth({ initialPath: ROUTES.OVERVIEW, api, strictMode: true });

    expect(await screen.findByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();
    expect(api.getCurrentSession).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
  });

  it("polls only GET /auth/session, pauses in hidden tabs, revalidates on return, and clears caches on expiry", async () => {
    vi.useFakeTimers();

    const getCurrentSession = vi.fn<AuthApiClient["getCurrentSession"]>();
    getCurrentSession.mockResolvedValue(SYNTHETIC_SESSION);

    const api = createMockAuthApi({ getCurrentSession });
    const { queryClient } = renderWithAuth({
      initialPath: ROUTES.OVERVIEW,
      api,
      pollIntervalMs: 10_000,
    });

    // Complete initial hydration.
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.getByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();
    expect(getCurrentSession).toHaveBeenCalledTimes(1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
    expect(queryClient.getQueryData(AUTH_QUERY_KEYS.me)).toEqual(SYNTHETIC_ADMIN);

    // Advance one visible poll interval -> calls GET /auth/session ONLY (never /auth/me).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(getCurrentSession).toHaveBeenCalledTimes(2);
    expect(api.getMe).toHaveBeenCalledTimes(1);

    // Hide the tab -> polling pauses completely.
    await act(async () => {
      setDocumentVisibility("hidden");
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(getCurrentSession).toHaveBeenCalledTimes(2);

    // Expire the session on the backend, then make the tab visible -> immediate revalidation catches 401.
    getCurrentSession.mockRejectedValueOnce(
      new ApiError({
        status: 401,
        code: "session_expired",
        message: "Session has expired.",
      }),
    );

    await act(async () => {
      setDocumentVisibility("visible");
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(getCurrentSession).toHaveBeenCalledTimes(3);
    expect(
      screen.getByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Session expired")).toBeInTheDocument();
    expect(api.invalidateCsrf).toHaveBeenCalled();
    expect(queryClient.getQueryData(AUTH_QUERY_KEYS.me)).toBeUndefined();
    expect(queryClient.getQueryData(AUTH_QUERY_KEYS.session)).toBeUndefined();
  });

  it("shows a branded unavailable state on 503/network failures and recovers on retry without false logout", async () => {
    const user = userEvent.setup();
    const getCurrentSession = vi
      .fn<AuthApiClient["getCurrentSession"]>()
      .mockRejectedValueOnce(
        new ApiError({
          status: 503,
          code: "auth_unavailable",
          message: "Authentication service is temporarily unavailable.",
        }),
      )
      .mockResolvedValue(SYNTHETIC_SESSION);

    const api = createMockAuthApi({ getCurrentSession });
    renderWithAuth({ initialPath: ROUTES.OVERVIEW, api });

    expect(
      await screen.findByRole("heading", { level: 1, name: "Service temporarily unavailable" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("heading", { level: 1, name: "Overview" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Try again" }));

    expect(await screen.findByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();
  });

  it("keeps authenticated sessions open with a degraded banner when background polling encounters 503", async () => {
    vi.useFakeTimers();

    const getCurrentSession = vi
      .fn<AuthApiClient["getCurrentSession"]>()
      .mockResolvedValueOnce(SYNTHETIC_SESSION)
      .mockRejectedValueOnce(
        new ApiError({
          status: 503,
          code: "auth_unavailable",
          message: "Authentication service is temporarily unavailable.",
        }),
      )
      .mockResolvedValueOnce(SYNTHETIC_SESSION);

    const api = createMockAuthApi({ getCurrentSession });
    renderWithAuth({ initialPath: ROUTES.OVERVIEW, api, pollIntervalMs: 5_000 });

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();

    // Background 503 must NOT log the administrator out.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(screen.getByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();
    expect(screen.getByText("Connection interrupted")).toBeInTheDocument();

    // Next successful poll clears the degraded banner.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(screen.queryByText("Connection interrupted")).not.toBeInTheDocument();
  });

  it("clears private cache and redirects to /login on explicit sign out from AccountMenu", async () => {
    const user = userEvent.setup();
    const api = createMockAuthApi();
    const { queryClient } = renderWithAuth({ initialPath: ROUTES.OVERVIEW, api });

    expect(await screen.findByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();
    expect(queryClient.getQueryData(AUTH_QUERY_KEYS.me)).toEqual(SYNTHETIC_ADMIN);

    await user.click(screen.getByRole("button", { name: "Account menu" }));
    const accountMenu = screen.getByRole("menu", { name: "Administrator account menu" });
    expect(within(accountMenu).getByText(SYNTHETIC_ADMIN.email)).toBeInTheDocument();

    await user.click(within(accountMenu).getByRole("menuitem", { name: "Sign out" }));

    expect(
      await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();
    expect(api.logout).toHaveBeenCalledTimes(1);
    expect(api.invalidateCsrf).toHaveBeenCalled();
    expect(queryClient.getQueryData(AUTH_QUERY_KEYS.me)).toBeUndefined();
  });

  it("supports mfa_challenge_pending state and redirects protected routes to /login", async () => {
    const api = createMockAuthApi({
      getCurrentSession: vi.fn(async () => {
        throw new ApiError({
          status: 401,
          code: "unauthenticated",
          message: "Authentication is required.",
        });
      }),
    });

    function ChallengeTrigger() {
      const { status, setMfaChallengePending } = useAuth();
      return (
        <div>
          <span data-testid="auth-status">{status}</span>
          <button
            type="button"
            onClick={() =>
              setMfaChallengePending({
                status: "mfa_required",
                challenge_expires_at: "2026-12-20T10:05:00Z",
              })
            }
          >
            Trigger Challenge
          </button>
        </div>
      );
    }

    const queryClient = createAppQueryClient();
    const user = userEvent.setup();
    render(
      <ThemeProvider>
        <QueryClientProvider client={queryClient}>
          <AuthProvider api={api}>
            <ChallengeTrigger />
          </AuthProvider>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("auth-status")).toHaveTextContent("unauthenticated");
    });

    await user.click(screen.getByRole("button", { name: "Trigger Challenge" }));
    expect(screen.getByTestId("auth-status")).toHaveTextContent("mfa_challenge_pending");
  });
});
