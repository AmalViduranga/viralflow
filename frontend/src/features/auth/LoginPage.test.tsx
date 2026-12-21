import { QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode } from "react";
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
  LoginChallengeResponse,
  MfaEnrollConfirmResponse,
  MfaEnrollResponse,
} from "@/types/auth";

const SYNTHETIC_ADMIN: AdminProfile = {
  id: "00000000-0000-0000-0000-000000000001",
  email: "admin@example.invalid",
  is_active: true,
  mfa_enabled: true,
  remaining_recovery_codes: 10,
  last_login_at: "2026-12-20T12:00:00Z",
};

const SYNTHETIC_SESSION: CurrentSession = {
  id: "00000000-0000-0000-0000-000000000010",
  device_label: "Chrome on Windows",
  ip_prefix: "203.0.113.0/24",
  created_at: "2026-12-20T12:00:00Z",
  last_activity_at: "2026-12-20T12:05:00Z",
  idle_expires_at: "2026-12-20T12:35:00Z",
  absolute_expires_at: "2026-12-21T12:00:00Z",
};

const SYNTHETIC_ENROLL_RESPONSE: MfaEnrollResponse = {
  otpauth_uri:
    "otpauth://totp/ViralFlow:admin%40example.invalid?secret=JBSWY3DPEHPK3PXP&issuer=ViralFlow&algorithm=SHA1&digits=6&period=30",
  manual_entry_key: "JBSWY3DPEHPK3PXP",
  issuer: "ViralFlow",
  digits: 6,
  period_seconds: 30,
};

const SYNTHETIC_RECOVERY_CODES = [
  "TEST-0001-AAAA",
  "TEST-0002-BBBB",
  "TEST-0003-CCCC",
  "TEST-0004-DDDD",
];

const SYNTHETIC_CONFIRM_RESPONSE: MfaEnrollConfirmResponse = {
  status: "authenticated",
  mfa_enabled: true,
  recovery_codes: SYNTHETIC_RECOVERY_CODES,
  session: {
    id: SYNTHETIC_SESSION.id,
    device_label: SYNTHETIC_SESSION.device_label,
    idle_expires_at: SYNTHETIC_SESSION.idle_expires_at,
    absolute_expires_at: SYNTHETIC_SESSION.absolute_expires_at,
  },
};

function createUnauthenticatedError(): ApiError {
  return new ApiError({
    status: 401,
    code: "unauthenticated",
    message: "Authentication is required.",
  });
}

function createMockAuthApi(overrides: Partial<AuthApiClient> = {}): AuthApiClient {
  return {
    getCsrf: vi.fn(async () => ({ csrf_token: "synthetic-csrf" })),
    getMe: vi.fn(async () => {
      throw createUnauthenticatedError();
    }),
    getCurrentSession: vi.fn(async () => {
      throw createUnauthenticatedError();
    }),
    listSessions: vi.fn(async () => ({ sessions: [] })),
    login: vi.fn(async () => ({
      status: "mfa_required" as const,
      challenge_expires_at: new Date(Date.now() + 300_000).toISOString(),
    })),
    startMfaEnrollment: vi.fn(async () => SYNTHETIC_ENROLL_RESPONSE),
    confirmMfaEnrollment: vi.fn(async () => SYNTHETIC_CONFIRM_RESPONSE),
    verifyMfaCode: vi.fn(async () => ({
      status: "authenticated" as const,
      session: SYNTHETIC_CONFIRM_RESPONSE.session,
    })),
    redeemMfaRecoveryCode: vi.fn(async () => ({
      status: "authenticated" as const,
      remaining_recovery_codes: 9,
      session: SYNTHETIC_CONFIRM_RESPONSE.session,
    })),
    logout: vi.fn(async () => undefined),
    logoutAll: vi.fn(async () => undefined),
    revokeSession: vi.fn(async () => undefined),
    changePassword: vi.fn(),
    regenerateRecoveryCodes: vi.fn(),
    invalidateCsrf: vi.fn(),
    ...overrides,
  };
}

function renderAuthApp({
  initialPath = ROUTES.LOGIN,
  api,
  strictMode = false,
}: {
  initialPath?: string;
  api: AuthApiClient;
  strictMode?: boolean;
}) {
  const queryClient = createAppQueryClient();
  const tree = (
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <AuthProvider api={api}>
          <MemoryRouter initialEntries={[initialPath]}>
            <AppRoutes />
          </MemoryRouter>
        </AuthProvider>
      </QueryClientProvider>
    </ThemeProvider>
  );

  return {
    ...render(strictMode ? <StrictMode>{tree}</StrictMode> : tree),
    queryClient,
  };
}

describe("Login, MFA enrollment, TOTP verification, and recovery interfaces", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("validates login inputs, toggles password visibility, rejects invalid credentials generically, and omits public signup controls", async () => {
    const user = userEvent.setup();
    const api = createMockAuthApi({
      login: vi.fn(async () => {
        throw new ApiError({
          status: 401,
          code: "invalid_credentials",
          message: "Invalid email or password.",
        });
      }),
    });

    renderAuthApp({ api });

    expect(
      await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();

    // No unsupported signup, social login, remember-me, or password reset links.
    expect(screen.queryByText(/sign up/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/remember me/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/forgot password/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Back to workspace shell/i)).not.toBeInTheDocument();

    // Empty submission shows inline validation without calling backend.
    await user.click(screen.getByRole("button", { name: "Sign In" }));
    expect(screen.getByText("Enter your administrator email address.")).toBeInTheDocument();
    expect(screen.getByText("Enter your password.")).toBeInTheDocument();
    expect(api.login).not.toHaveBeenCalled();

    // Toggle password visibility cleanly.
    const passwordInput = screen.getByLabelText("Password");
    expect(passwordInput).toHaveAttribute("type", "password");
    expect(passwordInput).toHaveAttribute("autocomplete", "current-password");
    await user.click(screen.getByRole("button", { name: "Show password" }));
    expect(passwordInput).toHaveAttribute("type", "text");
    await user.click(screen.getByRole("button", { name: "Hide password" }));
    expect(passwordInput).toHaveAttribute("type", "password");

    // Submit synthetic invalid credentials -> generic 401 error message.
    await user.type(screen.getByLabelText("Email address"), "admin@example.invalid");
    await user.type(passwordInput, "SyntheticWrongPassphrase!");
    await user.click(screen.getByRole("button", { name: "Sign In" }));

    expect(await screen.findByText("Invalid email or password.")).toBeInTheDocument();
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("prevents duplicate login submissions while a request is in flight", async () => {
    const user = userEvent.setup();
    let resolveLogin!: (res: LoginChallengeResponse) => void;
    const loginMock = vi.fn(
      () =>
        new Promise<LoginChallengeResponse>((resolve) => {
          resolveLogin = resolve;
        }),
    );

    const api = createMockAuthApi({ login: loginMock });
    renderAuthApp({ api });

    await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" });
    await user.type(screen.getByLabelText("Email address"), "admin@example.invalid");
    await user.type(screen.getByLabelText("Password"), "SyntheticValidPassphrase!");

    const submitButton = screen.getByRole("button", { name: "Sign In" });
    await user.click(submitButton);
    expect(submitButton).toBeDisabled();
    await user.click(submitButton);
    expect(loginMock).toHaveBeenCalledTimes(1);

    resolveLogin({
      status: "mfa_required",
      challenge_expires_at: new Date(Date.now() + 300_000).toISOString(),
    });

    expect(
      await screen.findByRole("heading", { level: 1, name: "Two-factor verification" }),
    ).toBeInTheDocument();
  });

  it("displays Retry-After countdown on HTTP 429 and re-enables sign in after cooldown", async () => {
    vi.useFakeTimers();

    const api = createMockAuthApi({
      login: vi.fn(async () => {
        throw new ApiError({
          status: 429,
          code: "rate_limited",
          message: "Too many authentication requests.",
          retryAfterSeconds: 3,
        });
      }),
    });

    renderAuthApp({ api });

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    fireEvent.change(screen.getByLabelText("Email address"), {
      target: { value: "admin@example.invalid" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "SyntheticPassphrase!" },
    });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Sign In" }));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.getByRole("alert")).toHaveTextContent(/Try again in 3s/i);
    const cooldownBtn = screen.getByRole("button", { name: /Try again in 3s/i });
    expect(cooldownBtn).toBeDisabled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(screen.getByRole("button", { name: /Try again in 1s/i })).toBeDisabled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(screen.getByRole("button", { name: "Sign In" })).toBeEnabled();
  });

  it("completes first-time MFA enrollment with local QR, manual key reveal/copy, one-time recovery acknowledgment, and return-path restoration", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });

    let authenticated = false;
    const api = createMockAuthApi({
      getCurrentSession: vi.fn(async () => {
        if (!authenticated) throw createUnauthenticatedError();
        return SYNTHETIC_SESSION;
      }),
      getMe: vi.fn(async () => {
        if (!authenticated) throw createUnauthenticatedError();
        return SYNTHETIC_ADMIN;
      }),
      login: vi.fn(async () => ({
        status: "mfa_enrollment_required" as const,
        challenge_expires_at: new Date(Date.now() + 300_000).toISOString(),
      })),
      confirmMfaEnrollment: vi.fn(async () => {
        authenticated = true;
        return SYNTHETIC_CONFIRM_RESPONSE;
      }),
    });

    // Visitor tries to open protected /channels -> redirected to /login with return destination.
    renderAuthApp({ initialPath: ROUTES.CHANNELS, api, strictMode: true });

    expect(
      await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();

    await user.type(screen.getByLabelText("Email address"), "admin@example.invalid");
    await user.type(screen.getByLabelText("Password"), "SyntheticAdminPassphrase!");
    await user.click(screen.getByRole("button", { name: "Sign In" }));

    // Password alone must NEVER grant dashboard access; shows enrollment screen instead.
    expect(
      await screen.findByRole("heading", { level: 1, name: "Set up two-factor authentication" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("heading", { level: 1, name: "Channels" })).not.toBeInTheDocument();

    // StrictMode must not issue duplicate POST /auth/mfa/enroll provisioning calls.
    expect(api.startMfaEnrollment).toHaveBeenCalledTimes(1);

    // Local SVG QR code is rendered directly in the DOM with zero external URLs.
    const qrRegion = screen.getByRole("img", {
      name: "Two-factor authenticator QR code generated locally",
    });
    expect(qrRegion.querySelector("svg")).not.toBeNull();

    // Manual key is hidden by default, revealed explicitly, and copied cleanly.
    expect(screen.queryByText(/JBSW Y3DP/)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Reveal key" }));
    expect(screen.getByText("JBSW Y3DP EHPK 3PXP")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Copy key" }));
    expect(writeText).toHaveBeenCalledWith(SYNTHETIC_ENROLL_RESPONSE.manual_entry_key);

    // Confirm with 6-digit code -> shows one-time recovery codes and holds redirect!
    await user.type(screen.getByLabelText("Confirmation code"), "123456");
    await user.click(screen.getByRole("button", { name: "Verify & Enable 2FA" }));

    expect(
      await screen.findByRole("heading", { level: 1, name: "Save recovery codes" }),
    ).toBeInTheDocument();
    for (const code of SYNTHETIC_RECOVERY_CODES) {
      expect(screen.getByText(code)).toBeInTheDocument();
    }

    // Must not redirect until administrator explicitly checks acknowledgment.
    const continueBtn = screen.getByRole("button", { name: "Continue to ViralFlow" });
    expect(continueBtn).toBeDisabled();
    expect(screen.queryByRole("heading", { level: 1, name: "Channels" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Copy recovery codes" }));
    expect(writeText).toHaveBeenCalledWith(SYNTHETIC_RECOVERY_CODES.join("\n"));

    await user.click(screen.getByRole("checkbox"));
    expect(continueBtn).toBeEnabled();
    await user.click(continueBtn);

    // Restores the validated /channels return destination after acknowledgment.
    expect(await screen.findByRole("heading", { level: 1, name: "Channels" })).toBeInTheDocument();
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("supports returning admin 6-digit TOTP paste verification and restores return destination", async () => {
    const user = userEvent.setup();
    let authenticated = false;

    const api = createMockAuthApi({
      getCurrentSession: vi.fn(async () => {
        if (!authenticated) throw createUnauthenticatedError();
        return SYNTHETIC_SESSION;
      }),
      getMe: vi.fn(async () => {
        if (!authenticated) throw createUnauthenticatedError();
        return SYNTHETIC_ADMIN;
      }),
      verifyMfaCode: vi.fn(async () => {
        authenticated = true;
        return {
          status: "authenticated" as const,
          session: SYNTHETIC_CONFIRM_RESPONSE.session,
        };
      }),
    });

    renderAuthApp({ initialPath: ROUTES.SESSIONS, api });

    await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" });
    await user.type(screen.getByLabelText("Email address"), "admin@example.invalid");
    await user.type(screen.getByLabelText("Password"), "SyntheticAdminPassphrase!");
    await user.click(screen.getByRole("button", { name: "Sign In" }));

    expect(
      await screen.findByRole("heading", { level: 1, name: "Two-factor verification" }),
    ).toBeInTheDocument();

    const otpInput = screen.getByLabelText("Authenticator code");
    expect(otpInput).toHaveAttribute("inputmode", "numeric");
    expect(otpInput).toHaveAttribute("autocomplete", "one-time-code");

    // Full-code paste strips spaces/punctuation and populates all 6 digits.
    fireEvent.paste(otpInput, {
      clipboardData: {
        getData: () => "654 321",
      },
    });
    expect(otpInput).toHaveValue("654321");

    await user.click(screen.getByRole("button", { name: "Verify & Sign In" }));
    expect(api.verifyMfaCode).toHaveBeenCalledWith({ code: "654321" });

    expect(await screen.findByRole("heading", { level: 1, name: "Sessions" })).toBeInTheDocument();
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("supports single-use recovery code redemption and handles expired challenges cleanly", async () => {
    const user = userEvent.setup();
    let authenticated = false;

    const redeemMock = vi
      .fn<AuthApiClient["redeemMfaRecoveryCode"]>()
      .mockRejectedValueOnce(
        new ApiError({
          status: 401,
          code: "invalid_challenge",
          message: "Authentication challenge is invalid or expired.",
        }),
      )
      .mockImplementationOnce(async () => {
        authenticated = true;
        return {
          status: "authenticated" as const,
          remaining_recovery_codes: 8,
          session: SYNTHETIC_CONFIRM_RESPONSE.session,
        };
      });

    const api = createMockAuthApi({
      getCurrentSession: vi.fn(async () => {
        if (!authenticated) throw createUnauthenticatedError();
        return SYNTHETIC_SESSION;
      }),
      getMe: vi.fn(async () => {
        if (!authenticated) throw createUnauthenticatedError();
        return SYNTHETIC_ADMIN;
      }),
      redeemMfaRecoveryCode: redeemMock,
    });

    renderAuthApp({ initialPath: ROUTES.LOGIN, api });

    await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" });
    await user.type(screen.getByLabelText("Email address"), "admin@example.invalid");
    await user.type(screen.getByLabelText("Password"), "SyntheticAdminPassphrase!");
    await user.click(screen.getByRole("button", { name: "Sign In" }));

    await screen.findByRole("heading", { level: 1, name: "Two-factor verification" });
    await user.click(screen.getByRole("button", { name: "Use a recovery code instead" }));

    await user.type(screen.getByLabelText("Single-use recovery code"), "TEST-0001-AAAA");
    await user.click(screen.getByRole("button", { name: "Verify Recovery Code" }));

    // Expired challenge displays clear message and lets user return to sign in.
    expect(await screen.findByText("Verification challenge expired")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Back to sign in" }));

    expect(
      await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();

    // Sign in again and complete recovery code redemption cleanly.
    await user.type(screen.getByLabelText("Email address"), "admin@example.invalid");
    await user.type(screen.getByLabelText("Password"), "SyntheticAdminPassphrase!");
    await user.click(screen.getByRole("button", { name: "Sign In" }));
    await screen.findByRole("heading", { level: 1, name: "Two-factor verification" });
    await user.click(screen.getByRole("button", { name: "Use a recovery code instead" }));
    await user.type(screen.getByLabelText("Single-use recovery code"), "TEST-0002-BBBB");
    await user.click(screen.getByRole("button", { name: "Verify Recovery Code" }));

    expect(await screen.findByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("handles network errors during login without crashing or storing secrets", async () => {
    const user = userEvent.setup();
    const api = createMockAuthApi({
      login: vi.fn(async () => {
        throw new ApiError({
          status: 0,
          code: "network_error",
          message: "Unable to reach the ViralFlow backend.",
          isNetworkError: true,
        });
      }),
    });

    renderAuthApp({ api });

    await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" });
    await user.type(screen.getByLabelText("Email address"), "admin@example.invalid");
    await user.type(screen.getByLabelText("Password"), "SyntheticAdminPassphrase!");
    await user.click(screen.getByRole("button", { name: "Sign In" }));

    expect(
      await screen.findByText(
        "Unable to reach the authentication service right now. Please try again shortly.",
      ),
    ).toBeInTheDocument();
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("ignores delayed MFA enrollment provisioning responses after challenge expiration or cancellation", async () => {
    vi.useFakeTimers();

    let resolveEnrollment!: (response: MfaEnrollResponse) => void;
    let capturedSignal: AbortSignal | undefined;

    const api = createMockAuthApi({
      login: vi.fn(async () => ({
        status: "mfa_enrollment_required" as const,
        challenge_expires_at: new Date(Date.now() + 2_000).toISOString(),
      })),
      startMfaEnrollment: vi.fn((signal?: AbortSignal) => {
        capturedSignal = signal;
        return new Promise<MfaEnrollResponse>((resolve) => {
          resolveEnrollment = resolve;
        });
      }),
    });

    renderAuthApp({ initialPath: ROUTES.LOGIN, api });

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    fireEvent.change(screen.getByLabelText("Email address"), {
      target: { value: "admin@example.invalid" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "SyntheticPassphrase!" },
    });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Sign In" }));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(
      screen.getByRole("heading", { level: 1, name: "Set up two-factor authentication" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Preparing your authenticator setup locally…")).toBeInTheDocument();

    // Advance past challenge expiration while startMfaEnrollment is still pending.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_500);
    });

    expect(screen.getByText("Verification challenge expired")).toBeInTheDocument();
    expect(capturedSignal?.aborted).toBe(true);

    // Late resolution of the stale enrollment response must NEVER repopulate QR or manual key.
    await act(async () => {
      resolveEnrollment(SYNTHETIC_ENROLL_RESPONSE);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.getByText("Verification challenge expired")).toBeInTheDocument();
    expect(
      screen.queryByRole("img", { name: "Two-factor authenticator QR code generated locally" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Reveal key" })).not.toBeInTheDocument();

    // Also verify cancellation while a provisioning request is in flight aborts and ignores late resolution.
    let resolveCanceledEnroll!: (response: MfaEnrollResponse) => void;
    let canceledSignal: AbortSignal | undefined;
    (api.login as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      status: "mfa_enrollment_required" as const,
      challenge_expires_at: new Date(Date.now() + 300_000).toISOString(),
    });
    (api.startMfaEnrollment as ReturnType<typeof vi.fn>).mockImplementationOnce(
      (signal?: AbortSignal) => {
        canceledSignal = signal;
        return new Promise<MfaEnrollResponse>((resolve) => {
          resolveCanceledEnroll = resolve;
        });
      },
    );

    fireEvent.click(screen.getByRole("button", { name: "Back to sign in" }));
    fireEvent.change(screen.getByLabelText("Email address"), {
      target: { value: "admin@example.invalid" },
    });
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "SyntheticPassphrase!" },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Sign In" }));
      await Promise.resolve();
      await Promise.resolve();
    });

    fireEvent.click(screen.getByRole("button", { name: "Back to sign in" }));
    expect(canceledSignal?.aborted).toBe(true);
    expect(
      screen.getByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();

    await act(async () => {
      resolveCanceledEnroll(SYNTHETIC_ENROLL_RESPONSE);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(
      screen.getByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("img", { name: "Two-factor authenticator QR code generated locally" }),
    ).not.toBeInTheDocument();
  });
});
