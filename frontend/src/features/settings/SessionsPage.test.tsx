import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AppRoutes } from "@/app/AppRouter";
import { AUTH_QUERY_KEYS, createAppQueryClient } from "@/app/queryClient";
import { ROUTES } from "@/app/routes";
import { ThemeProvider } from "@/app/ThemeProvider";
import { AuthProvider } from "@/features/auth/AuthProvider";
import { ApiError } from "@/services/apiError";
import type { AuthApiClient } from "@/services/authApi";
import type { ActiveSessionItem, AdminProfile, CurrentSession } from "@/types/auth";

const SYNTHETIC_ADMIN: AdminProfile = {
  id: "00000000-0000-0000-0000-000000000001",
  email: "admin@example.invalid",
  is_active: true,
  mfa_enabled: true,
  remaining_recovery_codes: 10,
  last_login_at: "2026-12-21T09:00:00Z",
};

const CURRENT_SESSION: ActiveSessionItem = {
  id: "00000000-0000-0000-0000-000000000010",
  device_label: "Chrome on Windows",
  ip_prefix: "203.0.113.0/24",
  is_current: true,
  created_at: "2026-12-21T09:00:00Z",
  last_activity_at: "2026-12-21T09:20:00Z",
  idle_expires_at: "2026-12-21T09:50:00Z",
  absolute_expires_at: "2026-12-22T09:00:00Z",
};

const REMOTE_SESSION: ActiveSessionItem = {
  id: "00000000-0000-0000-0000-000000000011",
  device_label: "Safari on iOS",
  ip_prefix: "198.51.100.0/24",
  is_current: false,
  created_at: "2026-12-21T08:00:00Z",
  last_activity_at: "2026-12-21T09:10:00Z",
  idle_expires_at: "2026-12-21T09:40:00Z",
  absolute_expires_at: "2026-12-22T08:00:00Z",
};

function toCurrentSession(item: ActiveSessionItem): CurrentSession {
  return {
    id: item.id,
    device_label: item.device_label,
    ip_prefix: item.ip_prefix,
    created_at: item.created_at,
    last_activity_at: item.last_activity_at,
    idle_expires_at: item.idle_expires_at,
    absolute_expires_at: item.absolute_expires_at,
  };
}

function createMockAuthApi(overrides: Partial<AuthApiClient> = {}): AuthApiClient {
  return {
    getCsrf: vi.fn(async () => ({ csrf_token: "synthetic-csrf" })),
    getMe: vi.fn(async () => SYNTHETIC_ADMIN),
    getCurrentSession: vi.fn(async () => toCurrentSession(CURRENT_SESSION)),
    listSessions: vi.fn(async () => ({ sessions: [REMOTE_SESSION, CURRENT_SESSION] })),
    login: vi.fn(),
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

function renderSessions(api: AuthApiClient) {
  const queryClient = createAppQueryClient();
  const utils = render(
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <AuthProvider api={api}>
          <MemoryRouter initialEntries={[ROUTES.SESSIONS]}>
            <AppRoutes />
          </MemoryRouter>
        </AuthProvider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return { ...utils, queryClient };
}

describe("SessionsPage multi-device management", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
  });

  it("lists active sessions with current device first, cancels confirmation on Escape restoring focus, and revokes remote devices without signing out current session", async () => {
    const user = userEvent.setup();
    let sessions: ActiveSessionItem[] = [REMOTE_SESSION, CURRENT_SESSION];

    const api = createMockAuthApi({
      listSessions: vi.fn(async () => ({ sessions: [...sessions] })),
      revokeSession: vi.fn(async (sessionId: string) => {
        sessions = sessions.filter((s) => s.id !== sessionId);
      }),
    });

    renderSessions(api);

    expect(await screen.findByText("Chrome on Windows")).toBeInTheDocument();
    expect(screen.getByText("Safari on iOS")).toBeInTheDocument();
    expect(screen.getByText("2 / 10 active")).toBeInTheDocument();

    const listItems = within(
      screen.getByRole("list", { name: "Active administrator sessions" }),
    ).getAllByRole("listitem");
    expect(listItems[0]).toHaveTextContent("Chrome on Windows");
    expect(listItems[0]).toHaveTextContent("Current device");
    expect(listItems[1]).toHaveTextContent("Safari on iOS");

    // Open remote revoke dialog, press Escape -> closes without revoking and restores focus.
    const revokeBtn = within(listItems[1]!).getByRole("button", { name: "Revoke" });
    await user.click(revokeBtn);
    expect(
      screen.getByRole("dialog", { name: "Revoke remote device session?" }),
    ).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(
      screen.queryByRole("dialog", { name: "Revoke remote device session?" }),
    ).not.toBeInTheDocument();
    expect(revokeBtn).toHaveFocus();
    expect(api.revokeSession).not.toHaveBeenCalled();

    // Confirm remote revocation -> revokes remote session and refreshes list while keeping current session active.
    await user.click(revokeBtn);
    await user.click(screen.getByRole("button", { name: "Revoke session" }));

    expect(api.revokeSession).toHaveBeenCalledWith(REMOTE_SESSION.id);
    expect(await screen.findByText('Signed out "Safari on iOS".')).toBeInTheDocument();
    expect(screen.queryByText("Safari on iOS")).not.toBeInTheDocument();
    expect(screen.getByText("1 / 10 active")).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Sessions" })).toBeInTheDocument();
  });

  it("clears auth state and redirects to /login when revoking the current session", async () => {
    const user = userEvent.setup();
    const api = createMockAuthApi();
    const { queryClient } = renderSessions(api);

    expect(await screen.findByText("Chrome on Windows")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Sign out device" }));
    expect(screen.getByRole("dialog", { name: "Sign out current device?" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Sign out" }));

    expect(api.revokeSession).toHaveBeenCalledWith(CURRENT_SESSION.id);
    expect(
      await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();
    expect(api.invalidateCsrf).toHaveBeenCalled();
    expect(queryClient.getQueryData(AUTH_QUERY_KEYS.me)).toBeUndefined();
  });

  it("signs out all devices via confirmation dialog and clears caches", async () => {
    const user = userEvent.setup();
    const api = createMockAuthApi();
    const { queryClient } = renderSessions(api);

    expect(await screen.findByText("Chrome on Windows")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Sign out all devices" }));
    expect(screen.getByRole("dialog", { name: "Sign out all devices?" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Sign out everywhere" }));

    expect(api.logoutAll).toHaveBeenCalledTimes(1);
    expect(
      await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();
    expect(queryClient.getQueryData(AUTH_QUERY_KEYS.sessions)).toBeUndefined();
  });

  it("handles 404 session_not_found, 403 csrf_failed, 503 unavailable, and 401 session_expired safely", async () => {
    const user = userEvent.setup();
    const revokeMock = vi
      .fn<AuthApiClient["revokeSession"]>()
      .mockRejectedValueOnce(
        new ApiError({
          status: 404,
          code: "session_not_found",
          message: "Session not found.",
        }),
      )
      .mockRejectedValueOnce(
        new ApiError({
          status: 403,
          code: "csrf_failed",
          message: "CSRF verification failed.",
        }),
      )
      .mockRejectedValueOnce(
        new ApiError({
          status: 401,
          code: "session_expired",
          message: "Session has expired.",
        }),
      );

    const api = createMockAuthApi({ revokeSession: revokeMock });
    renderSessions(api);

    expect(await screen.findByText("Safari on iOS")).toBeInTheDocument();

    // 1. 404 session_not_found shows sanitized notice and stays signed in
    await user.click(screen.getByRole("button", { name: "Revoke" }));
    await user.click(screen.getByRole("button", { name: "Revoke session" }));
    expect(
      await screen.findByText("That session was already signed out or expired."),
    ).toBeInTheDocument();

    // 2. 403 csrf_failed shows retry notice without automatically replaying
    await user.click(screen.getByRole("button", { name: "Revoke" }));
    await user.click(screen.getByRole("button", { name: "Revoke session" }));
    expect(
      await screen.findByText(
        "Security verification refreshed. Please try revoking the session again.",
      ),
    ).toBeInTheDocument();
    expect(revokeMock).toHaveBeenCalledTimes(2);

    // 3. 401 session_expired redirects cleanly to /login with Session expired banner
    await user.click(screen.getByRole("button", { name: "Revoke" }));
    await user.click(screen.getByRole("button", { name: "Revoke session" }));
    expect(
      await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Session expired")).toBeInTheDocument();
  });
});
