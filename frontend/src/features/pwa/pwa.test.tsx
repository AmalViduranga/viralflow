import { useState } from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import manifestRaw from "../../../public/manifest.webmanifest?raw";
import offlineHtmlRaw from "../../../public/offline.html?raw";
import swRaw from "../../../public/sw.js?raw";

import { AppRoutes } from "@/app/AppRouter";
import { createAppQueryClient } from "@/app/queryClient";
import { ROUTES } from "@/app/routes";
import { ThemeProvider } from "@/app/ThemeProvider";
import { AuthProvider } from "@/features/auth/AuthProvider";
import { InstallAppCard } from "@/features/pwa/InstallAppCard";
import type { BeforeInstallPromptEvent } from "@/features/pwa/PwaContext";
import { PwaProvider } from "@/features/pwa/PwaProvider";
import { PwaStatusBar } from "@/features/pwa/PwaStatusBar";
import { usePwa, useSensitivePwaLock } from "@/hooks/usePwa";
import {
  detectInstallPlatform,
  isAllowlistedStaticAssetUrl,
  isForbiddenCachePath,
  isSafeStaticCacheResponse,
  isSensitiveUpdateRoute,
} from "@/lib/pwaPolicy";
import { ApiError } from "@/services/apiError";
import type { AuthApiClient } from "@/services/authApi";

function setOnline(online: boolean) {
  Object.defineProperty(navigator, "onLine", {
    configurable: true,
    value: online,
  });
  window.dispatchEvent(new Event(online ? "online" : "offline"));
}

describe("PWA manifest, icons, service worker security policy, installation, and updates", () => {
  const originalMatchMedia = window.matchMedia;
  const originalServiceWorker = navigator.serviceWorker;

  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    setOnline(true);
  });

  afterEach(() => {
    window.matchMedia = originalMatchMedia;
    Object.defineProperty(navigator, "serviceWorker", {
      configurable: true,
      value: originalServiceWorker,
    });
    setOnline(true);
    vi.restoreAllMocks();
  });

  it("provides a valid Web App Manifest, branded offline fallback, and icon declarations", () => {
    const manifest = JSON.parse(manifestRaw) as {
      name: string;
      short_name: string;
      start_url: string;
      scope: string;
      display: string;
      background_color: string;
      theme_color: string;
      icons: Array<{ src: string; sizes: string; type: string; purpose: string }>;
    };

    expect(manifest.name).toBe("ViralFlow");
    expect(manifest.short_name).toBe("ViralFlow");
    expect(manifest.start_url).toBe("/overview");
    expect(manifest.scope).toBe("/");
    expect(manifest.display).toBe("standalone");
    expect(manifest.background_color).toBe("#0E0E13");
    expect(manifest.theme_color).toBe("#0E0E13");

    const purposes = manifest.icons.map((icon) => `${icon.sizes}:${icon.purpose}`);
    expect(purposes).toContain("192x192:any");
    expect(purposes).toContain("512x512:any");
    expect(purposes).toContain("192x192:maskable");
    expect(purposes).toContain("512x512:maskable");

    // Branded offline fallback never mentions or renders cached private dashboard data.
    expect(offlineHtmlRaw).toContain("You are currently offline");
    expect(offlineHtmlRaw).toContain("never cached for offline");
  });

  it("enforces strict static-only caching rules and excludes API, auth, health, and private responses", () => {
    const origin = "https://studio.viralflow.invalid";

    // Allowlisted static public assets only
    expect(isAllowlistedStaticAssetUrl(`${origin}/offline.html`, origin)).toBe(true);
    expect(isAllowlistedStaticAssetUrl(`${origin}/manifest.webmanifest`, origin)).toBe(true);
    expect(isAllowlistedStaticAssetUrl(`${origin}/icons/icon-192.png`, origin)).toBe(true);
    expect(isAllowlistedStaticAssetUrl(`${origin}/assets/index-abc123.js`, origin)).toBe(true);
    expect(isAllowlistedStaticAssetUrl(`${origin}/assets/index-abc123.css`, origin)).toBe(true);
    expect(isAllowlistedStaticAssetUrl(`${origin}/assets/inter-latin.woff2`, origin)).toBe(true);

    // Explicitly forbidden paths: API, auth, health, ready, cross-origin, query strings, HTML routes
    expect(isForbiddenCachePath("/api/v1/auth/me")).toBe(true);
    expect(isForbiddenCachePath("/API/v1/auth/me")).toBe(true);
    expect(isForbiddenCachePath("/api/v1/auth/session")).toBe(true);
    expect(isForbiddenCachePath("/api/v1/auth/csrf")).toBe(true);
    expect(isForbiddenCachePath("/api/v1/auth/login")).toBe(true);
    expect(isForbiddenCachePath("/health")).toBe(true);
    expect(isForbiddenCachePath("/HEALTH")).toBe(true);
    expect(isForbiddenCachePath("/ready")).toBe(true);

    expect(isAllowlistedStaticAssetUrl(`${origin}/api/v1/auth/me`, origin)).toBe(false);
    expect(isAllowlistedStaticAssetUrl(`${origin}/health`, origin)).toBe(false);
    expect(isAllowlistedStaticAssetUrl(`${origin}/ready`, origin)).toBe(false);
    expect(isAllowlistedStaticAssetUrl(`${origin}/overview`, origin)).toBe(false);
    expect(isAllowlistedStaticAssetUrl(`${origin}/assets/../api/v1/auth/me.js`, origin)).toBe(
      false,
    );
    expect(isAllowlistedStaticAssetUrl(`${origin}/assets/index-abc.js?token=1`, origin)).toBe(
      false,
    );
    expect(isAllowlistedStaticAssetUrl("https://cdn.other.invalid/assets/index.js", origin)).toBe(
      false,
    );

    // Sensitive routes where PWA update prompts are suppressed
    expect(isSensitiveUpdateRoute("/login")).toBe(true);
    expect(isSensitiveUpdateRoute("/settings")).toBe(true);
    expect(isSensitiveUpdateRoute("/SETTINGS")).toBe(true);
    expect(isSensitiveUpdateRoute("/overview")).toBe(false);
    expect(isSensitiveUpdateRoute("/channels")).toBe(false);

    // Response header safety checks
    expect(
      isSafeStaticCacheResponse({
        status: 200,
        type: "basic",
        cacheControl: "public, max-age=31536000, immutable",
        contentType: "application/javascript",
        hasSetCookie: false,
        pathname: "/assets/index-abc123.js",
      }),
    ).toBe(true);

    expect(
      isSafeStaticCacheResponse({
        status: 200,
        type: "basic",
        cacheControl: "no-store",
        contentType: "application/javascript",
        hasSetCookie: false,
        pathname: "/assets/index-abc123.js",
      }),
    ).toBe(false);

    expect(
      isSafeStaticCacheResponse({
        status: 200,
        type: "basic",
        cacheControl: "private",
        contentType: "application/javascript",
        hasSetCookie: false,
        pathname: "/assets/index-abc123.js",
      }),
    ).toBe(false);

    expect(
      isSafeStaticCacheResponse({
        status: 200,
        type: "basic",
        contentType: "application/json",
        hasSetCookie: false,
        pathname: "/assets/data.json",
      }),
    ).toBe(false);

    expect(
      isSafeStaticCacheResponse({
        status: 200,
        type: "basic",
        contentType: "text/html",
        hasSetCookie: false,
        pathname: "/overview",
      }),
    ).toBe(false);

    expect(
      isSafeStaticCacheResponse({
        status: 200,
        type: "basic",
        contentType: "application/javascript",
        hasSetCookie: true,
        pathname: "/assets/index-abc123.js",
      }),
    ).toBe(false);

    // Verify public/sw.js enforces non-GET/auth-header bypass, validated precaching, no-store check, cleanup, and controlled SKIP_WAITING.
    expect(swRaw).toContain('request.method !== "GET"');
    expect(swRaw).toContain('request.headers.has("authorization")');
    expect(swRaw).toContain('request.headers.has("x-csrf-token")');
    expect(swRaw).toContain('credentials: "omit"');
    expect(swRaw).toContain('normalized.startsWith("/api/")');
    expect(swRaw).toContain('cacheControl.includes("no-store")');
    expect(swRaw).toContain("caches.delete(key)");
    expect(swRaw).toContain('event.data.type === "SKIP_WAITING"');
    expect(swRaw).not.toContain("cache.addAll");
    expect(swRaw).not.toMatch(/addEventListener\s*\(\s*["']sync["']/);
  });

  it("handles native install prompts, hides install controls when installed, and detects platform guidance", async () => {
    const user = userEvent.setup();
    expect(detectInstallPlatform("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)", 5)).toBe(
      "ios-safari",
    );
    expect(detectInstallPlatform("Mozilla/5.0 (Linux; Android 15) Chrome/131.0", 5)).toBe(
      "android-chromium",
    );
    expect(detectInstallPlatform("Mozilla/5.0 (Windows NT 10.0) Edg/131.0", 0)).toBe(
      "desktop-chromium",
    );

    render(
      <PwaProvider enableServiceWorker={false}>
        <InstallAppCard />
      </PwaProvider>,
    );

    // Without beforeinstallprompt, shows manual guidance instead of intrusive popups.
    expect(screen.queryByRole("button", { name: "Install ViralFlow" })).not.toBeInTheDocument();

    // Dispatch synthetic beforeinstallprompt -> displays native install CTA.
    const promptMock = vi.fn(async () => undefined);
    const installEvent = new Event("beforeinstallprompt") as BeforeInstallPromptEvent;
    Object.assign(installEvent, {
      platforms: ["web"],
      prompt: promptMock,
      userChoice: Promise.resolve({ outcome: "accepted" as const, platform: "web" }),
    });

    await act(async () => {
      window.dispatchEvent(installEvent);
    });

    const installBtn = screen.getByRole("button", { name: "Install ViralFlow" });
    await user.click(installBtn);

    expect(promptMock).toHaveBeenCalledTimes(1);
    expect(await screen.findByText("Running as an installed app")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Install ViralFlow" })).not.toBeInTheDocument();
  });

  it("registers service worker only when enabled, surfaces controlled update banner, and displays offline/reconnect banners", async () => {
    const user = userEvent.setup();
    const reloadSpy = vi.fn();
    const postMessageSpy = vi.fn();

    let controllerChangeListener: (() => void) | null = null;
    const registerSpy = vi.fn(async () => ({
      waiting: { postMessage: postMessageSpy },
      installing: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));

    Object.defineProperty(navigator, "serviceWorker", {
      configurable: true,
      value: {
        controller: {},
        register: registerSpy,
        addEventListener: vi.fn((type: string, cb: () => void) => {
          if (type === "controllerchange") controllerChangeListener = cb;
        }),
        removeEventListener: vi.fn(),
      },
    });

    // 1. Disabled in dev -> never calls navigator.serviceWorker.register
    const { unmount } = render(
      <MemoryRouter initialEntries={[ROUTES.OVERVIEW]}>
        <PwaProvider enableServiceWorker={false} onReload={reloadSpy}>
          <PwaStatusBar />
        </PwaProvider>
      </MemoryRouter>,
    );
    expect(registerSpy).not.toHaveBeenCalled();
    unmount();

    // 2. Enabled in production -> registers /sw.js, shows controlled update banner without auto-reload
    render(
      <MemoryRouter initialEntries={[ROUTES.OVERVIEW]}>
        <PwaProvider enableServiceWorker={true} onReload={reloadSpy}>
          <PwaStatusBar />
        </PwaProvider>
      </MemoryRouter>,
    );

    expect(registerSpy).toHaveBeenCalledWith("/sw.js", { scope: "/", updateViaCache: "none" });
    expect(await screen.findByText("Update available")).toBeInTheDocument();
    expect(reloadSpy).not.toHaveBeenCalled();

    // Offline and reconnect feedback
    await act(async () => {
      setOnline(false);
    });
    expect(screen.getByText("Offline mode")).toBeInTheDocument();

    await act(async () => {
      setOnline(true);
    });
    expect(screen.getByText("Back online")).toBeInTheDocument();

    // Explicit Update now sends SKIP_WAITING and reloads on controllerchange
    await user.click(screen.getByRole("button", { name: "Update now" }));
    expect(postMessageSpy).toHaveBeenCalledWith({ type: "SKIP_WAITING" });

    await act(async () => {
      controllerChangeListener?.();
    });
    expect(reloadSpy).toHaveBeenCalledTimes(1);
  });

  it("preserves authentication guards on PWA launch (/overview) and never interrupts /login with update prompts", async () => {
    const mockAuthApi: AuthApiClient = {
      getCsrf: vi.fn(),
      getMe: vi.fn(async () => {
        throw new ApiError({ status: 401, code: "unauthenticated", message: "Auth required" });
      }),
      getCurrentSession: vi.fn(async () => {
        throw new ApiError({ status: 401, code: "unauthenticated", message: "Auth required" });
      }),
      listSessions: vi.fn(),
      login: vi.fn(),
      startMfaEnrollment: vi.fn(),
      confirmMfaEnrollment: vi.fn(),
      verifyMfaCode: vi.fn(),
      redeemMfaRecoveryCode: vi.fn(),
      logout: vi.fn(),
      logoutAll: vi.fn(),
      revokeSession: vi.fn(),
      changePassword: vi.fn(),
      regenerateRecoveryCodes: vi.fn(),
      invalidateCsrf: vi.fn(),
    };

    Object.defineProperty(navigator, "serviceWorker", {
      configurable: true,
      value: {
        controller: {},
        register: vi.fn(async () => ({
          waiting: { postMessage: vi.fn() },
          installing: null,
          addEventListener: vi.fn(),
          removeEventListener: vi.fn(),
        })),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      },
    });

    const queryClient = createAppQueryClient();
    render(
      <ThemeProvider>
        <QueryClientProvider client={queryClient}>
          <PwaProvider enableServiceWorker={true}>
            <AuthProvider api={mockAuthApi}>
              <MemoryRouter initialEntries={[ROUTES.OVERVIEW]}>
                <AppRoutes />
              </MemoryRouter>
            </AuthProvider>
          </PwaProvider>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    // Unauthenticated launch at start_url (/overview) still redirects cleanly to /login
    expect(
      await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();
    // Update banner must NOT appear on /login to avoid interrupting auth/MFA flows
    expect(screen.queryByText("Update available")).not.toBeInTheDocument();
  });

  it("suppresses PWA update prompts and blocks reload on /settings and while sensitive workflows hold a lock", async () => {
    const user = userEvent.setup();
    const postMessageSpy = vi.fn();
    const reloadSpy = vi.fn();
    let controllerChangeListener: (() => void) | null = null;

    Object.defineProperty(navigator, "serviceWorker", {
      configurable: true,
      value: {
        controller: {},
        register: vi.fn(async () => ({
          waiting: { postMessage: postMessageSpy },
          installing: null,
          addEventListener: vi.fn(),
          removeEventListener: vi.fn(),
        })),
        addEventListener: vi.fn((type: string, cb: () => void) => {
          if (type === "controllerchange") controllerChangeListener = cb;
        }),
        removeEventListener: vi.fn(),
      },
    });

    // 1. On /settings, update banner is suppressed even when a waiting worker exists,
    // while offline mode warning still displays cleanly.
    const { unmount } = render(
      <MemoryRouter initialEntries={[ROUTES.SETTINGS]}>
        <PwaProvider enableServiceWorker={true} onReload={reloadSpy}>
          <PwaStatusBar />
        </PwaProvider>
      </MemoryRouter>,
    );

    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.queryByText("Update available")).not.toBeInTheDocument();

    await act(async () => {
      setOnline(false);
    });
    expect(screen.getByText("Offline mode")).toBeInTheDocument();
    await act(async () => {
      setOnline(true);
    });
    unmount();

    // 2. Active sensitive flow lock on any route blocks both banner and applyUpdate/reload until released.
    function SensitiveHarness() {
      const [locked, setLocked] = useState(true);
      useSensitivePwaLock(locked);
      const { applyUpdate } = usePwa();
      return (
        <div>
          <PwaStatusBar />
          <button type="button" onClick={applyUpdate}>
            Force apply
          </button>
          <button type="button" onClick={() => setLocked(false)}>
            Release lock
          </button>
        </div>
      );
    }

    render(
      <MemoryRouter initialEntries={[ROUTES.OVERVIEW]}>
        <PwaProvider enableServiceWorker={true} onReload={reloadSpy}>
          <SensitiveHarness />
        </PwaProvider>
      </MemoryRouter>,
    );

    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.queryByText("Update available")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Force apply" }));
    expect(postMessageSpy).not.toHaveBeenCalled();

    await act(async () => {
      controllerChangeListener?.();
    });
    expect(reloadSpy).not.toHaveBeenCalled();

    // Once the sensitive workflow ends (e.g. recovery codes acknowledged), update prompt becomes available
    await user.click(screen.getByRole("button", { name: "Release lock" }));
    expect(await screen.findByText("Update available")).toBeInTheDocument();
  });

  it("revalidates session immediately on reconnect and clears private state if session expired offline", async () => {
    let sessionExpired = false;
    const getCurrentSession = vi.fn(async () => {
      if (sessionExpired) {
        throw new ApiError({ status: 401, code: "session_expired", message: "Session expired" });
      }
      return {
        id: "00000000-0000-0000-0000-000000000010",
        device_label: "Chrome on Windows",
        ip_prefix: "203.0.113.0/24",
        is_current: true,
        created_at: "2026-12-21T09:00:00Z",
        last_activity_at: "2026-12-21T09:20:00Z",
        idle_expires_at: "2026-12-21T09:50:00Z",
        absolute_expires_at: "2026-12-22T09:00:00Z",
      };
    });

    const mockAuthApi: AuthApiClient = {
      getCsrf: vi.fn(),
      getMe: vi.fn(async () => ({
        id: "00000000-0000-0000-0000-000000000001",
        email: "demo@example.invalid",
        is_active: true,
        mfa_enabled: true,
        remaining_recovery_codes: 9,
        last_login_at: "2026-12-21T09:00:00Z",
      })),
      getCurrentSession,
      listSessions: vi.fn(),
      login: vi.fn(),
      startMfaEnrollment: vi.fn(),
      confirmMfaEnrollment: vi.fn(),
      verifyMfaCode: vi.fn(),
      redeemMfaRecoveryCode: vi.fn(),
      logout: vi.fn(),
      logoutAll: vi.fn(),
      revokeSession: vi.fn(),
      changePassword: vi.fn(),
      regenerateRecoveryCodes: vi.fn(),
      invalidateCsrf: vi.fn(),
    };

    const queryClient = createAppQueryClient();
    render(
      <ThemeProvider>
        <QueryClientProvider client={queryClient}>
          <PwaProvider enableServiceWorker={false}>
            <AuthProvider api={mockAuthApi} pollIntervalMs={60_000}>
              <MemoryRouter initialEntries={[ROUTES.CHANNELS]}>
                <AppRoutes />
              </MemoryRouter>
            </AuthProvider>
          </PwaProvider>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    expect(await screen.findByRole("heading", { level: 1, name: "Channels" })).toBeInTheDocument();

    // Go offline, expire the session server-side, then come back online
    await act(async () => {
      setOnline(false);
    });
    sessionExpired = true;

    await act(async () => {
      setOnline(true);
    });

    // Reconnection immediately triggers non-extending session revalidation and redirects to /login
    expect(
      await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();
    expect(mockAuthApi.invalidateCsrf).toHaveBeenCalled();
  });
});
