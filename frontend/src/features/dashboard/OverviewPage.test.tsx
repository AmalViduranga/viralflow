import { QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createAppQueryClient } from "@/app/queryClient";
import { ThemeProvider } from "@/app/ThemeProvider";
import { AuthProvider } from "@/features/auth/AuthProvider";
import { ActiveChannelProvider } from "@/features/channels/ActiveChannelProvider";
import { OverviewPage } from "@/features/dashboard/OverviewPage";
import { BACKGROUND_POLL_HEADER_NAME, createApiClient } from "@/services/apiClient";
import { ApiError } from "@/services/apiError";
import type { AuthApiClient } from "@/services/authApi";
import type { ChannelsApiClient } from "@/services/channelsApi";
import { createHealthApi, type HealthApiClient } from "@/services/healthApi";
import type { JobsApiClient } from "@/services/jobsApi";
import type { AdminProfile, CurrentSession } from "@/types/auth";
import type { ChannelListItem } from "@/types/channels";
import type { HealthResponse, ReadinessResponse } from "@/types/health";

const SYNTHETIC_ADMIN: AdminProfile = {
  id: "00000000-0000-0000-0000-000000000001",
  email: "admin@example.invalid",
  is_active: true,
  mfa_enabled: true,
  remaining_recovery_codes: 9,
  last_login_at: "2026-12-21T01:00:00Z",
};

const SYNTHETIC_SESSION: CurrentSession = {
  id: "00000000-0000-0000-0000-000000000010",
  device_label: "Chrome on Windows",
  ip_prefix: "203.0.113.0/24",
  created_at: "2026-12-21T01:00:00Z",
  last_activity_at: "2026-12-21T01:05:00Z",
  idle_expires_at: "2026-12-21T01:35:00Z",
  absolute_expires_at: "2026-12-22T01:00:00Z",
};

const HEALTHY_LIVENESS: HealthResponse = {
  status: "healthy",
  service: "viralflow-api",
  version: "0.1.0",
};

const HEALTHY_READINESS: ReadinessResponse = {
  status: "ready",
  database: "connected",
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function createMockAuthApi(): AuthApiClient {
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
    changePassword: vi.fn(),
    regenerateRecoveryCodes: vi.fn(),
    invalidateCsrf: vi.fn(),
  };
}

function setOnlineState(online: boolean) {
  Object.defineProperty(navigator, "onLine", {
    configurable: true,
    value: online,
  });
  window.dispatchEvent(new Event(online ? "online" : "offline"));
}

function setVisibilityState(state: DocumentVisibilityState) {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    value: state,
  });
  document.dispatchEvent(new Event("visibilitychange"));
}

function createEmptyJobsApi(): JobsApiClient {
  return {
    listJobs: vi.fn(async () => ({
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
    })),
    getJobsSummary: vi.fn(async (channelId) => ({
      scope: { channel_id: channelId ?? null },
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
        queued_channel: channelId ? 0 : null,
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
      observed_at: "2026-12-21T01:05:00Z",
    })),
    getJobDetail: vi.fn(),
    enqueueMockJob: vi.fn(),
    cancelJob: vi.fn(),
    retryJob: vi.fn(),
  };
}

function makeChannelListItem(overrides: Partial<ChannelListItem> = {}): ChannelListItem {
  return {
    id: "11111111-1111-4111-8111-111111111111",
    slug: "twistloop",
    display_name: "TwistLoop",
    description: "Original short-form twists.",
    status: "active",
    version: 2,
    categories: ["mystery_horror"],
    language: "en",
    target_regions: ["US"],
    timezone: "America/New_York",
    daily_target: 2,
    automation_mode: "manual",
    auto_publish: false,
    destination_summary: {
      total: 2,
      active: 0,
      pending: 2,
      platforms: ["youtube", "facebook"],
    },
    activated_at: "2026-12-20T00:00:00Z",
    paused_at: null,
    archived_at: null,
    created_at: "2026-12-20T00:00:00Z",
    updated_at: "2026-12-20T00:00:00Z",
    ...overrides,
  };
}

function createChannelsApiWithItems(items: readonly ChannelListItem[]): ChannelsApiClient {
  const counts = {
    draft: items.filter((c) => c.status === "draft").length,
    active: items.filter((c) => c.status === "active").length,
    paused: items.filter((c) => c.status === "paused").length,
    archived: items.filter((c) => c.status === "archived").length,
  };
  return {
    listChannels: vi.fn(async () => ({
      items: [...items],
      pagination: { total: items.length, limit: 50, offset: 0 },
      counts_by_status: counts,
    })),
    getChannel: vi.fn(),
    createChannel: vi.fn(),
    updateChannel: vi.fn(),
    getChannelSettings: vi.fn(),
    updateChannelSettings: vi.fn(),
    getChannelSchedule: vi.fn(),
    replaceChannelSchedule: vi.fn(),
    listChannelDestinations: vi.fn(),
    createChannelDestination: vi.fn(),
    updateChannelDestination: vi.fn(),
    disconnectChannelDestination: vi.fn(),
    getNicheCatalog: vi.fn(),
    activateChannel: vi.fn(),
    pauseChannel: vi.fn(),
    resumeChannel: vi.fn(),
    archiveChannel: vi.fn(),
    reactivateChannel: vi.fn(),
    runLifecycleAction: vi.fn(),
  };
}

function renderOverview({
  healthApi,
  authApi = createMockAuthApi(),
  channelsApi,
  jobsApi = createEmptyJobsApi(),
  pollIntervalMs = 120_000,
}: {
  healthApi: HealthApiClient;
  authApi?: AuthApiClient;
  channelsApi?: ChannelsApiClient;
  jobsApi?: JobsApiClient;
  pollIntervalMs?: number;
}) {
  const queryClient = createAppQueryClient();
  const page = (
    <OverviewPage
      healthApi={healthApi}
      channelsApi={channelsApi}
      jobsApi={jobsApi}
      pollIntervalMs={pollIntervalMs}
    />
  );
  const utils = render(
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <AuthProvider api={authApi} pollIntervalMs={60_000}>
          <MemoryRouter initialEntries={["/overview"]}>
            {channelsApi ? (
              <ActiveChannelProvider api={channelsApi}>{page}</ActiveChannelProvider>
            ) : (
              page
            )}
          </MemoryRouter>
        </AuthProvider>
      </QueryClientProvider>
    </ThemeProvider>,
  );

  return { ...utils, authApi, jobsApi, queryClient };
}

describe("OverviewPage live system health monitoring", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    setOnlineState(true);
    setVisibilityState("visible");
  });

  afterEach(() => {
    vi.useRealTimers();
    setOnlineState(true);
    setVisibilityState("visible");
  });

  it("shows loading skeletons then displays live healthy API, database, admin, MFA, device, and empty channel states without duplicate auth calls", async () => {
    let resolveHealth!: (res: Response) => void;
    const fetchMock = vi.fn<typeof fetch>((input, init) => {
      const url = String(input);
      expect(new Headers(init?.headers).get(BACKGROUND_POLL_HEADER_NAME)).toBe("1");
      if (url === "/health") {
        return new Promise<Response>((resolve) => {
          resolveHealth = resolve;
        });
      }
      if (url === "/ready") {
        return Promise.resolve(jsonResponse(HEALTHY_READINESS, 200));
      }
      return Promise.resolve(new Response(null, { status: 404 }));
    });

    const healthApi = createHealthApi(createApiClient({ baseUrl: "", fetchImpl: fetchMock }));
    const { authApi } = renderOverview({ healthApi });

    expect(screen.getByText("Checking…")).toBeInTheDocument();

    resolveHealth(jsonResponse(HEALTHY_LIVENESS, 200));

    expect(await screen.findByText("All Systems Healthy")).toBeInTheDocument();
    expect(screen.getByText("Operational")).toBeInTheDocument();
    expect(screen.getByText("viralflow-api · v0.1.0")).toBeInTheDocument();
    expect(screen.getAllByText("Connected").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("admin@example.invalid")).toBeInTheDocument();
    expect(screen.getByText("MFA Active")).toBeInTheDocument();
    expect(screen.getByText("9 recovery codes remaining")).toBeInTheDocument();
    expect(screen.getByText("Chrome on Windows")).toBeInTheDocument();
    expect(screen.getByText("0 channels")).toBeInTheDocument();
    expect(screen.queryByText("Not checked yet")).not.toBeInTheDocument();

    // Reuses hydrated AuthProvider state without issuing extra /auth/me or /auth/session requests.
    expect(authApi.getMe).toHaveBeenCalledTimes(1);
    expect(authApi.getCurrentSession).toHaveBeenCalledTimes(1);
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("surfaces degraded database state when /health returns 200 and /ready returns 503", async () => {
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url === "/health") return jsonResponse(HEALTHY_LIVENESS, 200);
      if (url === "/ready") {
        return jsonResponse({ status: "not_ready", database: "unavailable" }, 503);
      }
      return new Response(null, { status: 404 });
    });

    const healthApi = createHealthApi(createApiClient({ baseUrl: "", fetchImpl: fetchMock }));
    renderOverview({ healthApi });

    expect(await screen.findByText("System Degraded")).toBeInTheDocument();
    expect(screen.getByText("Database readiness degraded")).toBeInTheDocument();
    expect(screen.getByText("Operational")).toBeInTheDocument();
    expect(screen.getByText("Unavailable")).toBeInTheDocument();
  });

  it("handles backend network failure and recovers cleanly via manual refresh without extending idle session", async () => {
    const user = userEvent.setup();
    let healthy = false;

    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      if (!healthy) {
        throw new TypeError("Failed to fetch");
      }
      const url = String(input);
      if (url === "/health") return jsonResponse(HEALTHY_LIVENESS, 200);
      if (url === "/ready") return jsonResponse(HEALTHY_READINESS, 200);
      return new Response(null, { status: 404 });
    });

    const healthApi = createHealthApi(createApiClient({ baseUrl: "", fetchImpl: fetchMock }));
    const { authApi } = renderOverview({ healthApi });

    expect(await screen.findByText("Backend Unavailable")).toBeInTheDocument();
    expect(screen.getByText("Backend service unavailable")).toBeInTheDocument();

    healthy = true;
    await user.click(screen.getByRole("button", { name: "Refresh system health" }));

    expect(await screen.findByText("All Systems Healthy")).toBeInTheDocument();
    expect(screen.queryByText("Backend service unavailable")).not.toBeInTheDocument();

    // Manual refresh revalidates non-extending /auth/session ONLY, never /auth/me.
    expect(authApi.getMe).toHaveBeenCalledTimes(1);
    expect(authApi.getCurrentSession).toHaveBeenCalledTimes(2);
  });

  it("pauses polling when offline or hidden and recovers automatically when back online", async () => {
    vi.useFakeTimers();

    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url === "/health") return jsonResponse(HEALTHY_LIVENESS, 200);
      if (url === "/ready") return jsonResponse(HEALTHY_READINESS, 200);
      return new Response(null, { status: 404 });
    });

    const healthApi = createHealthApi(createApiClient({ baseUrl: "", fetchImpl: fetchMock }));
    renderOverview({ healthApi, pollIntervalMs: 60_000 });

    // Initial load: 1x /health + 1x /ready = 2 fetch calls.
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText("All Systems Healthy")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // Advance 60s while visible and online -> 1 automatic poll (+2 calls = 4).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(fetchMock).toHaveBeenCalledTimes(4);

    // Hide tab -> polling pauses completely (no Neon compute activity while hidden).
    await act(async () => {
      setVisibilityState("hidden");
      await vi.advanceTimersByTimeAsync(180_000);
    });
    expect(screen.getByText("Paused (tab hidden)")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(4);

    // Return tab to visible and go offline -> shows offline state and disables Refresh.
    await act(async () => {
      setVisibilityState("visible");
      setOnlineState(false);
      await vi.advanceTimersByTimeAsync(120_000);
    });
    expect(screen.getByText("Browser offline")).toBeInTheDocument();
    expect(screen.getByText("Paused (offline)")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh system health" })).toBeDisabled();

    const callsWhileOffline = fetchMock.mock.calls.length;

    // Reconnect -> triggers automatic recovery check.
    await act(async () => {
      setOnlineState(true);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText("All Systems Healthy")).toBeInTheDocument();
    expect(fetchMock.mock.calls.length).toBeGreaterThan(callsWhileOffline);

    // Explicit click on Try again isn't needed when healthy, and Refresh is re-enabled.
    const refreshBtn = screen.getByRole("button", { name: "Refresh system health" });
    expect(refreshBtn).toBeEnabled();
    await act(async () => {
      fireEvent.click(refreshBtn);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(fetchMock.mock.calls.length).toBeGreaterThanOrEqual(callsWhileOffline + 4);
  });

  it("aggregates zero, pending OAuth, and connected destinations across multiple channels without outdated worker copy", async () => {
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url === "/health") return jsonResponse(HEALTHY_LIVENESS, 200);
      if (url === "/ready") return jsonResponse(HEALTHY_READINESS, 200);
      return new Response(null, { status: 404 });
    });
    const healthApi = createHealthApi(createApiClient({ baseUrl: "", fetchImpl: fetchMock }));
    const channelsApi = createChannelsApiWithItems([
      makeChannelListItem({
        id: "11111111-1111-4111-8111-111111111111",
        daily_target: 2,
        destination_summary: {
          total: 2,
          active: 0,
          pending: 2,
          platforms: ["youtube", "facebook"],
        },
      }),
      makeChannelListItem({
        id: "22222222-2222-4222-8222-222222222222",
        slug: "pixellaughs",
        display_name: "PixelLaughs",
        daily_target: 3,
        destination_summary: { total: 2, active: 1, pending: 0, platforms: ["youtube"] },
      }),
    ]);

    renderOverview({ healthApi, channelsApi });

    expect(
      await screen.findByText("1 connected · 2 pending OAuth · 1 inactive"),
    ).toBeInTheDocument();
    expect(screen.getByText("5 videos / day")).toBeInTheDocument();
    expect(screen.queryByText(/NaN/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Automated workers are not active yet/i)).not.toBeInTheDocument();
    expect(
      screen.getByText(/Automated generation and live publishing remain disabled/i),
    ).toBeInTheDocument();
  });

  it("preserves legitimate zero destinations (0 configured) and renders Unavailable instead of NaN on malformed fields", async () => {
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url === "/health") return jsonResponse(HEALTHY_LIVENESS, 200);
      if (url === "/ready") return jsonResponse(HEALTHY_READINESS, 200);
      return new Response(null, { status: 404 });
    });
    const healthApi = createHealthApi(createApiClient({ baseUrl: "", fetchImpl: fetchMock }));

    // Case 1: Legitimate zero destinations across an active channel
    const zeroChannelsApi = createChannelsApiWithItems([
      makeChannelListItem({
        destination_summary: { total: 0, active: 0, pending: 0, platforms: [] },
      }),
    ]);
    const first = renderOverview({ healthApi, channelsApi: zeroChannelsApi });
    expect(await screen.findByText("0 configured")).toBeInTheDocument();
    first.unmount();

    // Case 2: Malformed API payload (e.g., active undefined / daily_target NaN) -> never renders NaN!
    const malformedChannel = makeChannelListItem({
      daily_target: Number.NaN,
      destination_summary: {
        total: 2,
        active: undefined as unknown as number,
        pending: 2,
        platforms: ["youtube"],
      },
    });
    const malformedChannelsApi = createChannelsApiWithItems([malformedChannel]);
    renderOverview({ healthApi, channelsApi: malformedChannelsApi });

    expect(
      await screen.findByText("Destination counts could not be verified from the API response."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Daily video target summary could not be verified from the API response."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/NaN/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Infinity/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/undefined/i)).not.toBeInTheDocument();
  });

  it("handles partial API failure on jobs summary and distinguishes last-known cached data after refresh failure", async () => {
    const user = userEvent.setup();
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url === "/health") return jsonResponse(HEALTHY_LIVENESS, 200);
      if (url === "/ready") return jsonResponse(HEALTHY_READINESS, 200);
      return new Response(null, { status: 404 });
    });
    const healthApi = createHealthApi(createApiClient({ baseUrl: "", fetchImpl: fetchMock }));

    let failJobs = false;
    const jobsApi: JobsApiClient = {
      ...createEmptyJobsApi(),
      getJobsSummary: vi.fn<JobsApiClient["getJobsSummary"]>(async (channelId) => {
        if (failJobs) {
          throw new ApiError({
            status: 503,
            code: "service_unavailable",
            message: "Queue summary temporarily unreachable.",
          });
        }
        return {
          scope: { channel_id: channelId ?? null },
          counts_by_status: {
            queued: 1,
            running: 1,
            retry_scheduled: 0,
            cancel_requested: 0,
            completed: 4,
            failed: 0,
            cancelled: 0,
          },
          active_jobs_count: 2,
          capacity: {
            queued_global: 1,
            max_queued_global: 200,
            queued_channel: null,
            max_queued_per_channel: 25,
            max_active_per_channel: 1,
          },
          workers: {
            online_count: 1,
            busy_count: 1,
            idle_count: 0,
            draining_count: 0,
            offline_count: 0,
            stale_count: 0,
            stale_threshold_seconds: 90,
            items: [
              {
                worker_name: "vf-worker-1",
                status: "busy" as const,
                is_online: true,
                is_stale: false,
                concurrency_limit: 1,
                supported_job_types: ["mock_noop"],
                current_job_id: null,
                started_at: "2026-12-21T01:00:00Z",
                last_heartbeat_at: "2026-12-21T01:04:50Z",
              },
            ],
          },
          unclaimable_queued_count: 0,
          mock_jobs_enabled: true,
          observed_at: "2026-12-21T01:05:00Z",
        };
      }),
    };

    renderOverview({ healthApi, jobsApi });
    expect(await screen.findByText("1 Online · 1 Busy")).toBeInTheDocument();

    // Subsequent refresh fails -> cached queue counts remain visible but are explicitly labeled Last known!
    failJobs = true;
    await user.click(screen.getByRole("button", { name: "Refresh system health" }));
    expect(await screen.findByText("Last known")).toBeInTheDocument();
    expect(
      screen.getByText(/Showing last known queue snapshot — live refresh failed/i),
    ).toBeInTheDocument();
  });
});
