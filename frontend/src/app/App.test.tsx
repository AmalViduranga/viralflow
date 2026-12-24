import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "@/app/App";
import { ThemeProvider } from "@/app/ThemeProvider";

describe("App root shell", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.history.pushState({}, "", "/");
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("hydrates authenticated root / into /overview inside AppShell with skip link", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url === "/api/v1/auth/session") {
        return new Response(
          JSON.stringify({
            id: "00000000-0000-0000-0000-000000000010",
            device_label: "Chrome on Windows",
            ip_prefix: "203.0.113.0/24",
            created_at: "2026-12-20T10:00:00Z",
            last_activity_at: "2026-12-20T10:10:00Z",
            idle_expires_at: "2026-12-20T10:40:00Z",
            absolute_expires_at: "2026-12-21T10:00:00Z",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url === "/api/v1/auth/me") {
        return new Response(
          JSON.stringify({
            id: "00000000-0000-0000-0000-000000000001",
            email: "admin@example.invalid",
            is_active: true,
            mfa_enabled: true,
            remaining_recovery_codes: 10,
            last_login_at: "2026-12-20T10:00:00Z",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url === "/health") {
        return new Response(
          JSON.stringify({ status: "healthy", service: "viralflow-api", version: "0.1.0" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url === "/ready") {
        return new Response(JSON.stringify({ status: "ready", database: "connected" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(null, { status: 404 });
    });

    render(
      <ThemeProvider>
        <App />
      </ThemeProvider>,
    );

    expect(
      await screen.findByRole("heading", { level: 1, name: "Overview" }, { timeout: 4000 }),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Skip to main content" })).toHaveAttribute(
      "href",
      "#main-content",
    );
    expect(screen.getByRole("banner")).toBeInTheDocument();
    expect(screen.getByRole("main")).toHaveAttribute("id", "main-content");
    expect(window.location.pathname).toBe("/overview");
  });

  it("redirects unauthenticated root / visitors to /login", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({
          detail: { code: "unauthenticated", message: "Authentication is required." },
        }),
        { status: 401, headers: { "Content-Type": "application/json" } },
      ),
    );

    render(
      <ThemeProvider>
        <App />
      </ThemeProvider>,
    );

    expect(
      await screen.findByRole("heading", { level: 1, name: "Sign in to ViralFlow" }),
    ).toBeInTheDocument();
    expect(window.location.pathname).toBe("/login");
  });
});
