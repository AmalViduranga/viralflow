import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AppRoutes } from "@/app/AppRouter";
import { createAppQueryClient } from "@/app/queryClient";
import { ROUTES } from "@/app/routes";
import { ThemeProvider } from "@/app/ThemeProvider";
import { AuthProvider } from "@/features/auth/AuthProvider";
import { SIDEBAR_STORAGE_KEY } from "@/lib/sidebar";
import { ApiError } from "@/services/apiError";
import type { AuthApiClient } from "@/services/authApi";

function createTestAuthApi(authenticated: boolean): AuthApiClient {
  return {
    getCsrf: vi.fn(async () => ({ csrf_token: "synthetic-csrf" })),
    getMe: vi.fn(async () => {
      if (!authenticated) {
        throw new ApiError({
          status: 401,
          code: "unauthenticated",
          message: "Authentication is required.",
        });
      }
      return {
        id: "00000000-0000-0000-0000-000000000001",
        email: "admin@example.invalid",
        is_active: true,
        mfa_enabled: true,
        remaining_recovery_codes: 10,
        last_login_at: "2026-12-20T10:00:00Z",
      };
    }),
    getCurrentSession: vi.fn(async () => {
      if (!authenticated) {
        throw new ApiError({
          status: 401,
          code: "unauthenticated",
          message: "Authentication is required.",
        });
      }
      return {
        id: "00000000-0000-0000-0000-000000000010",
        device_label: "Chrome on Windows",
        ip_prefix: "203.0.113.0/24",
        created_at: "2026-12-20T10:00:00Z",
        last_activity_at: "2026-12-20T10:10:00Z",
        idle_expires_at: "2026-12-20T10:40:00Z",
        absolute_expires_at: "2026-12-21T10:00:00Z",
      };
    }),
    listSessions: vi.fn(async () => ({ sessions: [] })),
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
  };
}

function renderAtRoute(initialPath: string, authenticated = true) {
  const queryClient = createAppQueryClient();
  return render(
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <AuthProvider api={createTestAuthApi(authenticated)}>
          <MemoryRouter initialEntries={[initialPath]}>
            <AppRoutes />
          </MemoryRouter>
        </AuthProvider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

describe("Application routing, responsive shell, and accessible navigation", () => {
  beforeEach(() => {
    window.localStorage.clear();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url =
        typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url === "/health") {
        return new Response(
          JSON.stringify({ status: "healthy", service: "viralflow-api", version: "0.5.0" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url === "/ready") {
        return new Response(JSON.stringify({ status: "ready", database: "connected" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.startsWith("/api/v1/channels")) {
        return new Response(
          JSON.stringify({
            items: [],
            pagination: { total: 0, limit: 50, offset: 0 },
            counts_by_status: { draft: 0, active: 0, paused: 0, archived: 0 },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.startsWith("/api/v1/jobs/summary")) {
        return new Response(
          JSON.stringify({
            scope: { channel_id: null },
            counts_by_status: {
              queued: 0,
              running: 0,
              retry_scheduled: 0,
              cancel_requested: 0,
              completed: 0,
              failed: 0,
              cancelled: 0,
            },
            active_jobs_count: 0,
            capacity: {
              queued_global: 0,
              max_queued_global: 200,
              queued_channel: null,
              max_queued_per_channel: 25,
              max_active_per_channel: 1,
            },
            workers: {
              online_count: 0,
              busy_count: 0,
              idle_count: 0,
              draining_count: 0,
              offline_count: 0,
              stale_count: 0,
              stale_threshold_seconds: 90,
              items: [],
            },
            unclaimable_queued_count: 0,
            mock_jobs_enabled: false,
            observed_at: "2026-12-20T10:10:00Z",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.startsWith("/api/v1/jobs")) {
        return new Response(
          JSON.stringify({
            items: [],
            pagination: { total: 0, limit: 20, offset: 0 },
            counts_by_status: {
              queued: 0,
              running: 0,
              retry_scheduled: 0,
              cancel_requested: 0,
              completed: 0,
              failed: 0,
              cancelled: 0,
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(
        JSON.stringify({ detail: { code: "not_found", message: "Not mocked" } }),
        { status: 404, headers: { "Content-Type": "application/json" } },
      );
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders all admin routes with active aria-current navigation indicators when authenticated", async () => {
    const user = userEvent.setup();
    renderAtRoute(ROUTES.OVERVIEW, true);

    expect(await screen.findByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();

    const mainNav = screen.getByRole("navigation", { name: "Main navigation" });
    expect(within(mainNav).getByRole("link", { name: "Overview" })).toHaveAttribute(
      "aria-current",
      "page",
    );

    await user.click(within(mainNav).getByRole("link", { name: "Channels" }));
    expect(screen.getByRole("heading", { level: 1, name: "Channels" })).toBeInTheDocument();
    expect(within(mainNav).getByRole("link", { name: "Channels" })).toHaveAttribute(
      "aria-current",
      "page",
    );

    await user.click(within(mainNav).getByRole("link", { name: "Sessions" }));
    expect(screen.getByRole("heading", { level: 1, name: "Sessions" })).toBeInTheDocument();
    expect(within(mainNav).getByRole("link", { name: "Sessions" })).toHaveAttribute(
      "aria-current",
      "page",
    );

    await user.click(within(mainNav).getByRole("link", { name: "Settings" }));
    expect(screen.getByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
    expect(within(mainNav).getByRole("link", { name: "Settings" })).toHaveAttribute(
      "aria-current",
      "page",
    );
  });

  it("renders /login outside the admin shell when unauthenticated and NotFoundPage for unknown routes", async () => {
    const { unmount } = renderAtRoute(ROUTES.LOGIN, false);
    expect(
      await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("complementary", { name: "Primary sidebar" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Mobile navigation" })).not.toBeInTheDocument();
    unmount();

    renderAtRoute("/does-not-exist", false);
    expect(screen.getByRole("heading", { name: "Page not found" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to overview" })).toHaveAttribute(
      "href",
      ROUTES.OVERVIEW,
    );
  });

  it("collapses and expands the desktop sidebar and persists non-sensitive preference", async () => {
    const user = userEvent.setup();
    renderAtRoute(ROUTES.OVERVIEW, true);

    const sidebar = await screen.findByRole("complementary", { name: "Primary sidebar" });
    expect(sidebar).toHaveAttribute("data-collapsed", "false");

    const collapseBtn = screen.getByRole("button", { name: "Collapse sidebar" });
    expect(collapseBtn).toHaveAttribute("aria-expanded", "true");
    await user.click(collapseBtn);

    expect(sidebar).toHaveAttribute("data-collapsed", "true");
    expect(window.localStorage.getItem(SIDEBAR_STORAGE_KEY)).toBe("true");

    const expandBtn = screen.getByRole("button", { name: "Expand sidebar" });
    expect(expandBtn).toHaveAttribute("aria-expanded", "false");
    await user.click(expandBtn);

    expect(sidebar).toHaveAttribute("data-collapsed", "false");
    expect(window.localStorage.getItem(SIDEBAR_STORAGE_KEY)).toBe("false");
  });

  it("opens mobile More menu dialog, closes on Escape restoring focus, and navigates to Settings", async () => {
    const user = userEvent.setup();
    renderAtRoute(ROUTES.OVERVIEW, true);

    const moreButton = await screen.findByRole("button", { name: "More navigation options" });
    await user.click(moreButton);

    const dialog = screen.getByRole("dialog", { name: "More" });
    expect(dialog).toBeInTheDocument();

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "More" })).not.toBeInTheDocument();
    expect(moreButton).toHaveFocus();

    await user.click(moreButton);
    const secondaryNav = screen.getByRole("navigation", { name: "Secondary navigation" });
    await user.click(within(secondaryNav).getByRole("link", { name: "Settings" }));
    expect(screen.getByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "More" })).not.toBeInTheDocument();
  });

  it("handles keyboard Escape and focus restoration for ChannelSelector and AccountMenu", async () => {
    const user = userEvent.setup();
    renderAtRoute(ROUTES.OVERVIEW, true);

    const channelBtn = await screen.findByRole("button", { name: /No channels/i });
    await user.click(channelBtn);
    expect(screen.getByRole("menu", { name: "Channel selector" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("menu", { name: "Channel selector" })).not.toBeInTheDocument();
    expect(channelBtn).toHaveFocus();

    const accountBtn = screen.getByRole("button", { name: "Account menu" });
    await user.click(accountBtn);
    expect(screen.getByRole("menu", { name: "Administrator account menu" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(
      screen.queryByRole("menu", { name: "Administrator account menu" }),
    ).not.toBeInTheDocument();
    expect(accountBtn).toHaveFocus();
  });
});
