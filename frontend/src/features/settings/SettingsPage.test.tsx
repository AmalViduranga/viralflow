import { QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AppRoutes } from "@/app/AppRouter";
import { createAppQueryClient } from "@/app/queryClient";
import { ROUTES } from "@/app/routes";
import { ThemeProvider } from "@/app/ThemeProvider";
import { AuthProvider } from "@/features/auth/AuthProvider";
import { ApiError } from "@/services/apiError";
import type { AuthApiClient } from "@/services/authApi";
import type {
  AdminProfile,
  CurrentSession,
  PasswordChangeResponse,
  RecoveryCodeRegenerateResponse,
} from "@/types/auth";

const SYNTHETIC_ADMIN: AdminProfile = {
  id: "00000000-0000-0000-0000-000000000001",
  email: "admin@example.invalid",
  is_active: true,
  mfa_enabled: true,
  remaining_recovery_codes: 7,
  last_login_at: "2026-12-21T09:00:00Z",
};

const SYNTHETIC_SESSION: CurrentSession = {
  id: "00000000-0000-0000-0000-000000000010",
  device_label: "Chrome on Windows",
  ip_prefix: "203.0.113.0/24",
  created_at: "2026-12-21T09:00:00Z",
  last_activity_at: "2026-12-21T09:20:00Z",
  idle_expires_at: "2026-12-21T09:50:00Z",
  absolute_expires_at: "2026-12-22T09:00:00Z",
};

const NEW_RECOVERY_CODES = ["NEWC-0001-AAAA", "NEWC-0002-BBBB", "NEWC-0003-CCCC", "NEWC-0004-DDDD"];

function createMockAuthApi(overrides: Partial<AuthApiClient> = {}): AuthApiClient {
  return {
    getCsrf: vi.fn(async () => ({ csrf_token: "synthetic-csrf" })),
    getMe: vi.fn(async () => SYNTHETIC_ADMIN),
    getCurrentSession: vi.fn(async () => SYNTHETIC_SESSION),
    listSessions: vi.fn(async () => ({ sessions: [] })),
    login: vi.fn(),
    startMfaEnrollment: vi.fn(),
    confirmMfaEnrollment: vi.fn(),
    verifyMfaCode: vi.fn(),
    redeemMfaRecoveryCode: vi.fn(),
    logout: vi.fn(async () => undefined),
    logoutAll: vi.fn(async () => undefined),
    revokeSession: vi.fn(async () => undefined),
    changePassword: vi.fn(async () => ({
      status: "password_changed" as const,
      other_sessions_revoked: true,
    })),
    regenerateRecoveryCodes: vi.fn(async () => ({
      recovery_codes: NEW_RECOVERY_CODES,
    })),
    invalidateCsrf: vi.fn(),
    ...overrides,
  };
}

function renderSettings(api: AuthApiClient) {
  const queryClient = createAppQueryClient();
  const utils = render(
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <AuthProvider api={api}>
          <MemoryRouter initialEntries={[ROUTES.SETTINGS]}>
            <AppRoutes />
          </MemoryRouter>
        </AuthProvider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return { ...utils, queryClient };
}

describe("SettingsPage profile, password change, and recovery code management", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("renders read-only admin profile and theme toggle without email-change or MFA-disable controls", async () => {
    const api = createMockAuthApi();
    renderSettings(api);

    expect(await screen.findByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
    expect(screen.getByText("admin@example.invalid")).toBeInTheDocument();
    expect(screen.getByText("Enabled (TOTP)")).toBeInTheDocument();
    expect(screen.getByText("7 remaining")).toBeInTheDocument();

    // Must never auto-regenerate recovery codes or offer unsupported email/MFA-disable controls.
    expect(api.regenerateRecoveryCodes).not.toHaveBeenCalled();
    expect(screen.queryByText(/change email/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/disable mfa/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/disable two-factor/i)).not.toBeInTheDocument();
  });

  it("validates password policy, distinguishes invalid reauth 401 from expired session, prevents duplicate submit, and clears inputs on rotation", async () => {
    const user = userEvent.setup();
    let resolveSuccess!: (res: PasswordChangeResponse) => void;
    const changePasswordMock = vi
      .fn<AuthApiClient["changePassword"]>()
      .mockRejectedValueOnce(
        new ApiError({
          status: 401,
          code: "invalid_credentials",
          message: "Invalid email or password.",
        }),
      )
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "weak_password",
          message: "Password is too common. Choose a stronger passphrase.",
        }),
      )
      .mockImplementationOnce(
        () =>
          new Promise<PasswordChangeResponse>((resolve) => {
            resolveSuccess = resolve;
          }),
      );

    const api = createMockAuthApi({ changePassword: changePasswordMock });
    renderSettings(api);

    await screen.findByRole("heading", { level: 1, name: "Settings" });

    // Short password fails client-side policy before calling API.
    const currentInput = document.querySelector<HTMLInputElement>(
      'input[name="current_password"]',
    )!;
    const newInput = screen.getByLabelText("New password");
    const confirmInput = screen.getByLabelText("Confirm new password");
    const totpInput = screen.getByLabelText("Fresh authenticator code");

    await user.type(currentInput, "SyntheticOldPassphrase!");
    await user.type(newInput, "too-short");
    await user.type(confirmInput, "too-short");
    await user.type(totpInput, "123456");
    await user.click(screen.getByRole("button", { name: "Update Password" }));

    expect(screen.getByText("Password must be at least 14 characters long.")).toBeInTheDocument();
    expect(changePasswordMock).not.toHaveBeenCalled();

    // 1. Wrong current password (401 invalid_credentials) keeps session alive!
    await user.clear(newInput);
    await user.clear(confirmInput);
    await user.type(newInput, "Valid Unicode Space Passphrase 2026!");
    await user.type(confirmInput, "Valid Unicode Space Passphrase 2026!");
    await user.click(screen.getByRole("button", { name: "Update Password" }));

    expect(
      await screen.findByText("Current password is incorrect. Your session remains active."),
    ).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
    expect(totpInput).toHaveValue("");

    // 2. 422 weak_password surfaces backend policy error cleanly
    await user.type(totpInput, "654321");
    await user.click(screen.getByRole("button", { name: "Update Password" }));
    expect(
      await screen.findByText("Password is too common. Choose a stronger passphrase."),
    ).toBeInTheDocument();

    // 3. Valid submission prevents duplicate clicks, rotates session, refreshes state, and wipes inputs
    await user.type(totpInput, "777888");
    const submitBtn = screen.getByRole("button", { name: "Update Password" });
    await user.click(submitBtn);
    expect(submitBtn).toBeDisabled();
    await user.click(submitBtn);
    expect(changePasswordMock).toHaveBeenCalledTimes(3);

    resolveSuccess({ status: "password_changed", other_sessions_revoked: true });

    expect(
      await screen.findByText(
        "Password updated. Your current session was rotated and all other devices were signed out.",
      ),
    ).toBeInTheDocument();
    expect(currentInput).toHaveValue("");
    expect(newInput).toHaveValue("");
    expect(confirmInput).toHaveValue("");
    expect(totpInput).toHaveValue("");
    expect(api.getCurrentSession).toHaveBeenCalledTimes(2);
    expect(api.getMe).toHaveBeenCalledTimes(2);
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("regenerates recovery codes only after explicit confirmation, supports copy and local download, requires acknowledgment, and clears sensitive state", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });

    const createObjectURL = vi.fn(() => "blob:synthetic-recovery-file");
    const revokeObjectURL = vi.fn();
    Object.defineProperty(URL, "createObjectURL", { configurable: true, value: createObjectURL });
    Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: revokeObjectURL });
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    let remainingCodes = 7;
    let resolveRegen!: (res: RecoveryCodeRegenerateResponse) => void;
    const regenMock = vi.fn(
      () =>
        new Promise<RecoveryCodeRegenerateResponse>((resolve) => {
          resolveRegen = resolve;
        }),
    );

    const api = createMockAuthApi({
      getMe: vi.fn(async () => ({ ...SYNTHETIC_ADMIN, remaining_recovery_codes: remainingCodes })),
      regenerateRecoveryCodes: regenMock,
    });

    renderSettings(api);
    await screen.findByRole("heading", { level: 1, name: "Settings" });

    const passwordInput = document.querySelector<HTMLInputElement>(
      'input[name="recovery_current_password"]',
    )!;
    const totpInput = screen.getByLabelText("Authenticator code for recovery reset");

    await user.type(passwordInput, "SyntheticAdminPassphrase!");
    await user.type(totpInput, "246810");
    await user.click(screen.getByRole("button", { name: "Regenerate Recovery Codes" }));

    // Confirmation dialog opens before any backend request is sent.
    const dialog = screen.getByRole("dialog", { name: "Replace all recovery codes?" });
    expect(dialog).toBeInTheDocument();
    expect(regenMock).not.toHaveBeenCalled();

    // Canceling dialog aborts cleanly without calling backend.
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(regenMock).not.toHaveBeenCalled();

    // Confirming sends one request and disables confirm button against duplicate clicks.
    await user.click(screen.getByRole("button", { name: "Regenerate Recovery Codes" }));
    const confirmBtn = screen.getByRole("button", { name: "Replace recovery codes" });
    await user.click(confirmBtn);
    expect(confirmBtn).toBeDisabled();
    await user.click(confirmBtn);
    expect(regenMock).toHaveBeenCalledTimes(1);

    remainingCodes = 10;
    resolveRegen({ recovery_codes: NEW_RECOVERY_CODES });

    expect(await screen.findByText("Save your new recovery codes now")).toBeInTheDocument();
    for (const code of NEW_RECOVERY_CODES) {
      expect(screen.getByText(code)).toBeInTheDocument();
    }
    expect(screen.getByText("10 remaining")).toBeInTheDocument();

    // Copy and local download work without external requests.
    await user.click(screen.getByRole("button", { name: "Copy codes" }));
    expect(writeText).toHaveBeenCalledWith(NEW_RECOVERY_CODES.join("\n"));

    await user.click(screen.getByRole("button", { name: "Download .txt" }));
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(clickSpy).toHaveBeenCalledTimes(1);
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:synthetic-recovery-file");

    // Dismissal requires explicit acknowledgment and clears all recovery codes from DOM.
    const dismissBtn = screen.getByRole("button", { name: "I've saved my recovery codes" });
    expect(dismissBtn).toBeDisabled();

    await user.click(screen.getByRole("checkbox"));
    expect(dismissBtn).toBeEnabled();
    await user.click(dismissBtn);

    expect(
      screen.getByText("New recovery codes are active and have been cleared from this screen."),
    ).toBeInTheDocument();
    for (const code of NEW_RECOVERY_CODES) {
      expect(screen.queryByText(code)).not.toBeInTheDocument();
    }
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("redirects to /login on 401 session_expired during settings mutation and supports 429 countdown", async () => {
    vi.useFakeTimers();

    const changePasswordMock = vi
      .fn<AuthApiClient["changePassword"]>()
      .mockRejectedValueOnce(
        new ApiError({
          status: 429,
          code: "rate_limited",
          message: "Too many authentication requests.",
          retryAfterSeconds: 2,
        }),
      )
      .mockRejectedValueOnce(
        new ApiError({
          status: 401,
          code: "session_expired",
          message: "Session has expired.",
        }),
      );

    const api = createMockAuthApi({ changePassword: changePasswordMock });
    renderSettings(api);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    const currentInput = document.querySelector<HTMLInputElement>(
      'input[name="current_password"]',
    )!;
    const newInput = screen.getByLabelText("New password");
    const confirmInput = screen.getByLabelText("Confirm new password");
    const totpInput = screen.getByLabelText("Fresh authenticator code");

    fireEvent.change(currentInput, { target: { value: "SyntheticOldPassphrase!" } });
    fireEvent.change(newInput, { target: { value: "SyntheticBrandNewPassphrase!" } });
    fireEvent.change(confirmInput, { target: { value: "SyntheticBrandNewPassphrase!" } });
    fireEvent.change(totpInput, { target: { value: "123456" } });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Update Password" }));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.getByRole("button", { name: /Try again in 2s/i })).toBeDisabled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(screen.getByRole("button", { name: "Update Password" })).toBeEnabled();

    fireEvent.change(totpInput, { target: { value: "654321" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Update Password" }));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(
      screen.getByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Session expired")).toBeInTheDocument();
  });
});
