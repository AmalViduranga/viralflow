import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { createAppQueryClient } from "@/app/queryClient";
import { ROUTES } from "@/app/routes";
import { ThemeProvider } from "@/app/ThemeProvider";
import { AppShell } from "@/components/layout";
import { AuthGuardBoundary } from "@/features/auth/AuthGuardBoundary";
import { AuthProvider } from "@/features/auth/AuthProvider";
import { LoginPage } from "@/features/auth/LoginPage";
import { ChannelDetailPage } from "@/features/channels/ChannelDetailPage";
import { ChannelsDashboardPage } from "@/features/channels/ChannelsDashboardPage";
import { ChannelWizardPage } from "@/features/channels/wizard/ChannelWizardPage";
import { OverviewPage } from "@/features/dashboard/OverviewPage";
import { createApiClient } from "@/services/apiClient";
import { ApiError } from "@/services/apiError";
import type { AuthApiClient } from "@/services/authApi";
import type { ChannelsApiClient } from "@/services/channelsApi";
import { createHealthApi, type HealthApiClient } from "@/services/healthApi";
import type { JobsApiClient } from "@/services/jobsApi";
import type {
  ChannelDetail,
  ChannelListItem,
  ChannelListResponse,
  ChannelScheduleResponse,
  NicheCatalogResponse,
} from "@/types/channels";

const CH_TWISTLOOP: ChannelListItem = {
  id: "11111111-1111-1111-1111-111111111111",
  slug: "twistloop",
  display_name: "TwistLoop",
  description: "Sharp original comedy shorts.",
  status: "active",
  version: 3,
  categories: ["comedy_memes"],
  language: "en",
  target_regions: ["US", "GB"],
  timezone: "America/New_York",
  daily_target: 2,
  automation_mode: "semi_auto",
  auto_publish: false,
  destination_summary: {
    total: 2,
    active: 0,
    pending: 2,
    platforms: ["facebook", "youtube"],
  },
  activated_at: "2026-12-18T10:00:00Z",
  paused_at: null,
  archived_at: null,
  created_at: "2026-12-15T10:00:00Z",
  updated_at: "2026-12-24T10:00:00Z",
};

const CH_SIGNAL: ChannelListItem = {
  id: "22222222-2222-2222-2222-222222222222",
  slug: "signal-pulse",
  display_name: "Signal Pulse",
  description: "Daily tech explainers.",
  status: "draft",
  version: 1,
  categories: ["trending_topics"],
  language: "en",
  target_regions: ["US"],
  timezone: "Asia/Colombo",
  daily_target: 1,
  automation_mode: "manual",
  auto_publish: false,
  destination_summary: { total: 0, active: 0, pending: 0, platforms: [] },
  activated_at: null,
  paused_at: null,
  archived_at: null,
  created_at: "2026-12-21T07:00:00Z",
  updated_at: "2026-12-24T07:00:00Z",
};

const CH_PAUSED: ChannelListItem = {
  ...CH_SIGNAL,
  id: "33333333-3333-3333-3333-333333333333",
  slug: "night-vault",
  display_name: "Night Vault",
  status: "paused",
  paused_at: "2026-12-22T09:00:00Z",
};

const CH_ARCHIVED: ChannelListItem = {
  ...CH_SIGNAL,
  id: "44444444-4444-4444-4444-444444444444",
  slug: "legacy-clips",
  display_name: "Legacy Clips",
  status: "archived",
  archived_at: "2026-12-20T09:00:00Z",
};

function makeDetail(item: ChannelListItem): ChannelDetail {
  return {
    id: item.id,
    slug: item.slug,
    display_name: item.display_name,
    description: item.description,
    status: item.status,
    branding_config: {},
    version: item.version,
    activated_at: item.activated_at,
    paused_at: item.paused_at,
    archived_at: item.archived_at,
    created_at: item.created_at,
    updated_at: item.updated_at,
    settings: {
      language: item.language,
      target_regions: item.target_regions,
      timezone: item.timezone,
      categories: item.categories,
      custom_niches: [],
      daily_target: item.daily_target,
      daily_generation_limit: item.daily_target + 2,
      retention_hours: 24,
      min_duration_seconds: 20,
      target_duration_seconds: 35,
      max_duration_seconds: 55,
      automation_mode: item.automation_mode,
      auto_generate: item.automation_mode !== "manual",
      auto_publish: item.auto_publish,
      require_manual_review: true,
      schedule_optimization_enabled: false,
      content_preferences: { schema_version: 1 },
      media_preferences: { schema_version: 1 },
      version: 1,
      created_at: item.created_at,
      updated_at: item.updated_at,
    },
    destinations: [],
  };
}

function makeSchedule(item: ChannelListItem): ChannelScheduleResponse {
  return {
    channel_id: item.id,
    timezone: item.timezone,
    daily_target: item.daily_target,
    daily_generation_limit: item.daily_target + 2,
    quota_timezone_boundary: "channel_local_day",
    schedule_optimization_enabled: false,
    version: 1,
    slots: [
      {
        id: `slot-${item.slug}`,
        day_of_week: 0,
        slot_time_local: "12:00",
        enabled: true,
        source: "manual",
        created_at: item.created_at,
        updated_at: item.updated_at,
      },
    ],
    next_scheduled_utc: ["2026-12-28T17:00:00Z"],
    next_scheduled_previews: [
      {
        day_of_week: 0,
        slot_time_local: "12:00",
        scheduled_utc: "2026-12-28T17:00:00Z",
        local_resolved_iso: "2026-12-28T12:00:00-05:00",
        dst_adjustment: "none",
      },
    ],
    execution_readiness: {
      channel_active: item.status === "active",
      automation_configured: item.automation_mode !== "manual",
      auto_publish_configured: false,
      active_schedule_slots: 1,
      configured_destinations: item.destination_summary.total,
      pending_authorization_destinations: item.destination_summary.pending,
      connected_destinations: item.destination_summary.active,
      publishing_eligible_destinations: 0,
      oauth_integrations_available: false,
      worker_pipeline_operational: false,
      can_auto_generate_now: false,
      can_auto_publish_now: false,
      blocking_reasons:
        item.status === "archived"
          ? ["channel_archived", "worker_pipeline_not_deployed"]
          : ["destinations_pending_oauth_authorization", "worker_pipeline_not_deployed"],
    },
    updated_at: item.updated_at,
  };
}

const CATALOG: NicheCatalogResponse = {
  niches: [{ slug: "comedy_memes", label: "Comedy & Memes", description: "", predefined: true }],
  custom_niches_supported: true,
  max_channel_niches: 10,
  max_custom_niches: 5,
};

function createHealthyHealthApi(): HealthApiClient {
  const fetchMock = vi.fn<typeof fetch>(async (input) => {
    const url = String(input);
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
  return createHealthApi(createApiClient({ baseUrl: "", fetchImpl: fetchMock }));
}

function createTestAuthApi(): AuthApiClient {
  return {
    getCsrf: vi.fn(async () => ({ csrf_token: "synthetic-csrf" })),
    getMe: vi.fn(async () => ({
      id: "00000000-0000-0000-0000-000000000001",
      email: "admin@example.invalid",
      is_active: true,
      mfa_enabled: true,
      remaining_recovery_codes: 9,
      last_login_at: "2026-12-24T09:00:00Z",
    })),
    getCurrentSession: vi.fn(async () => ({
      id: "00000000-0000-0000-0000-000000000010",
      device_label: "Chrome on Windows",
      ip_prefix: "203.0.113.0/24",
      created_at: "2026-12-24T09:00:00Z",
      last_activity_at: "2026-12-24T09:05:00Z",
      idle_expires_at: "2026-12-24T09:35:00Z",
      absolute_expires_at: "2026-12-25T09:00:00Z",
    })),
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

function createMockChannelsApi(
  items: ChannelListItem[] = [CH_TWISTLOOP, CH_SIGNAL, CH_PAUSED, CH_ARCHIVED],
  overrides?: Partial<ChannelsApiClient>,
): ChannelsApiClient {
  const byId = new Map(items.map((i) => [i.id, i]));
  const counts = {
    active: items.filter((i) => i.status === "active").length,
    draft: items.filter((i) => i.status === "draft").length,
    paused: items.filter((i) => i.status === "paused").length,
    archived: items.filter((i) => i.status === "archived").length,
  };

  return {
    listChannels: vi.fn(async (): Promise<ChannelListResponse> => ({
      items,
      pagination: { total: items.length, limit: 50, offset: 0 },
      counts_by_status: counts,
    })),
    getChannel: vi.fn(async (id) => makeDetail(byId.get(id) ?? CH_TWISTLOOP)),
    createChannel: vi.fn(async (payload) =>
      makeDetail({
        ...CH_SIGNAL,
        id: "55555555-5555-5555-5555-555555555555",
        display_name: payload.display_name,
        slug: payload.slug,
      }),
    ),
    updateChannel: vi.fn(async (id) => makeDetail(byId.get(id) ?? CH_TWISTLOOP)),
    getChannelSettings: vi.fn(async (id) => {
      const target = byId.get(id) ?? CH_TWISTLOOP;
      return {
        channel_id: target.id,
        ...makeDetail(target).settings!,
        execution_readiness: makeSchedule(target).execution_readiness,
      };
    }),
    updateChannelSettings: vi.fn(),
    getChannelSchedule: vi.fn(async (id) => makeSchedule(byId.get(id) ?? CH_TWISTLOOP)),
    replaceChannelSchedule: vi.fn(),
    listChannelDestinations: vi.fn(async () => ({ items: [], total: 0 })),
    createChannelDestination: vi.fn(),
    updateChannelDestination: vi.fn(),
    disconnectChannelDestination: vi.fn(),
    getNicheCatalog: vi.fn(async () => CATALOG),
    activateChannel: vi.fn(),
    pauseChannel: vi.fn(),
    resumeChannel: vi.fn(),
    archiveChannel: vi.fn(),
    reactivateChannel: vi.fn(),
    runLifecycleAction: vi.fn(),
    ...overrides,
  };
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
      observed_at: "2026-12-24T12:00:00Z",
    })),
    getJobDetail: vi.fn(),
    enqueueMockJob: vi.fn(),
    cancelJob: vi.fn(),
    retryJob: vi.fn(),
  };
}

function renderWorkspace(
  channelsApi: ChannelsApiClient,
  initialPath: string = ROUTES.OVERVIEW,
  authApi: AuthApiClient = createTestAuthApi(),
) {
  const queryClient = createAppQueryClient();
  const healthApi = createHealthyHealthApi();
  const jobsApi = createEmptyJobsApi();

  return {
    queryClient,
    authApi,
    ...render(
      <ThemeProvider>
        <QueryClientProvider client={queryClient}>
          <AuthProvider api={authApi}>
            <MemoryRouter initialEntries={[initialPath]}>
              <Routes>
                <Route path={ROUTES.LOGIN} element={<LoginPage />} />
                <Route element={<AuthGuardBoundary />}>
                  <Route element={<AppShell channelsApi={channelsApi} />}>
                    <Route
                      path={ROUTES.OVERVIEW}
                      element={
                        <OverviewPage
                          healthApi={healthApi}
                          channelsApi={channelsApi}
                          jobsApi={jobsApi}
                        />
                      }
                    />
                    <Route
                      path={ROUTES.CHANNELS}
                      element={<ChannelsDashboardPage api={channelsApi} />}
                    />
                    <Route
                      path={ROUTES.CHANNEL_NEW}
                      element={<ChannelWizardPage api={channelsApi} />}
                    />
                    <Route
                      path={ROUTES.CHANNEL_DETAIL}
                      element={<ChannelDetailPage api={channelsApi} />}
                    />
                    <Route
                      path={ROUTES.CHANNEL_EDIT}
                      element={<ChannelWizardPage api={channelsApi} />}
                    />
                  </Route>
                </Route>
              </Routes>
            </MemoryRouter>
          </AuthProvider>
        </QueryClientProvider>
      </ThemeProvider>,
    ),
  };
}

describe("VF-035 Global Channel Selector & Live Overview Dashboard", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
  });

  it("hydrates populated Overview counts without N+1 calls, supports selector search/selection/archived handling, and ignores stale responses", async () => {
    const user = userEvent.setup();
    let resolveSlowTwistLoop!: (val: ChannelScheduleResponse) => void;

    const api = createMockChannelsApi([CH_TWISTLOOP, CH_SIGNAL, CH_PAUSED, CH_ARCHIVED], {
      getChannelSchedule: vi.fn((id) => {
        if (id === CH_TWISTLOOP.id) {
          return new Promise<ChannelScheduleResponse>((resolve) => {
            resolveSlowTwistLoop = resolve;
          });
        }
        return Promise.resolve(makeSchedule(id === CH_ARCHIVED.id ? CH_ARCHIVED : CH_SIGNAL));
      }),
    });

    renderWorkspace(api, ROUTES.OVERVIEW);

    // Populated workspace summary on Overview with zero N+1 schedule calls.
    expect(await screen.findByText("4 channels")).toBeInTheDocument();
    expect(screen.getByText("4 videos / day")).toBeInTheDocument();
    expect(screen.getByText(/0 connected · 2 pending OAuth/i)).toBeInTheDocument();
    expect(api.getChannelSchedule).not.toHaveBeenCalled();

    // Open Global Channel Selector, verify search & explicit archived section.
    const selectorTrigger = screen.getByRole("button", { name: /channel selector: all channels/i });
    await user.click(selectorTrigger);
    const menu = screen.getByRole("menu", { name: "Channel selector" });
    expect(within(menu).getByText("TwistLoop")).toBeInTheDocument();
    expect(within(menu).getByText("Archived (1)")).toBeInTheDocument();

    await user.type(within(menu).getByLabelText(/search workspace channels/i), "twist");
    expect(within(menu).getByText("TwistLoop")).toBeInTheDocument();
    expect(within(menu).queryByText("Signal Pulse")).not.toBeInTheDocument();

    // Select TwistLoop (slow schedule fetch starts), then quickly switch to Signal Pulse!
    await user.click(within(menu).getByRole("menuitemradio", { name: /twistloop/i }));
    expect(await screen.findByText("/twistloop · America/New_York")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /channel selector: twistloop/i }));
    await user.click(
      within(screen.getByRole("menu", { name: "Channel selector" })).getByRole("menuitemradio", {
        name: /signal pulse/i,
      }),
    );

    expect(await screen.findByText("/signal-pulse · Asia/Colombo")).toBeInTheDocument();
    expect(await screen.findByText("1 target · 3 max/day")).toBeInTheDocument();

    // Now resolve the stale TwistLoop response late — Signal Pulse's Overview must NOT be overwritten!
    resolveSlowTwistLoop(makeSchedule(CH_TWISTLOOP));
    await waitFor(() => {
      expect(screen.getByText("/signal-pulse · Asia/Colombo")).toBeInTheDocument();
      expect(screen.getByText("1 target · 3 max/day")).toBeInTheDocument();
    });

    // Select archived channel explicitly -> shows archived notice and hides Edit setup link.
    await user.click(screen.getByRole("button", { name: /channel selector: signal pulse/i }));
    const archivedMenu = screen.getByRole("menu", { name: "Channel selector" });
    await user.click(within(archivedMenu).getByRole("button", { name: /archived \(1\)/i }));
    await user.click(within(archivedMenu).getByRole("menuitemradio", { name: /legacy clips/i }));

    expect(await screen.findByText("Archived channel")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /edit setup/i })).not.toBeInTheDocument();

    // Zero private channel metadata stored in browser storage.
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("protects unsaved wizard edits when switching channels via Global Channel Selector and isolates /channels/new across creations", async () => {
    const user = userEvent.setup();
    const api = createMockChannelsApi([CH_TWISTLOOP, CH_SIGNAL]);

    renderWorkspace(api, `/channels/${CH_TWISTLOOP.id}/edit`);

    // Route syncs header selector to TwistLoop automatically.
    const nameInput = await screen.findByLabelText(/channel display name/i);
    expect(nameInput).toHaveValue("TwistLoop");
    expect(
      await screen.findByRole("button", { name: /channel selector: twistloop/i }),
    ).toBeInTheDocument();

    // Dirty the wizard form and try switching to Signal Pulse via global header selector.
    await user.type(nameInput, " Unsaved");
    await user.click(screen.getByRole("button", { name: /channel selector: twistloop/i }));
    await user.click(
      within(screen.getByRole("menu", { name: "Channel selector" })).getByRole("menuitemradio", {
        name: /signal pulse/i,
      }),
    );

    // Unsaved changes guard blocks silent discard!
    const guardDialog = screen.getByRole("dialog");
    expect(within(guardDialog).getByText(/discard unsaved changes/i)).toBeInTheDocument();
    await user.click(within(guardDialog).getByRole("button", { name: "Cancel" }));
    expect(nameInput).toHaveValue("TwistLoop Unsaved");

    // Try Create Channel again and confirm discard -> loads clean blank `/channels/new`.
    await user.click(screen.getByRole("button", { name: /channel selector: twistloop/i }));
    await user.click(
      within(screen.getByRole("menu", { name: "Channel selector" })).getByRole("menuitem", {
        name: /create channel/i,
      }),
    );
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: /discard and switch/i }),
    );
    expect(
      await screen.findByRole("heading", { level: 1, name: "Create channel" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(/channel display name/i)).toHaveValue("");

    // VF-034B cross-channel isolation regression: create draft, then click Create Channel again -> completely blank!
    await user.type(screen.getByLabelText(/channel display name/i), "Fresh Channel");
    await user.click(screen.getByRole("button", { name: /create draft & continue/i }));
    expect(await screen.findByText("Language & target markets")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /channel selector:/i }));
    await user.click(
      within(screen.getByRole("menu", { name: "Channel selector" })).getByRole("menuitem", {
        name: /create channel/i,
      }),
    );
    expect(
      await screen.findByRole("heading", { level: 1, name: "Create channel" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(/channel display name/i)).toHaveValue("");
  });

  it("handles API errors with retry, empty workspace fallback, missing selection recovery, and logout/401 cleanup", async () => {
    const user = userEvent.setup();
    let mode: "error" | "populated" | "removed" = "error";

    const api = createMockChannelsApi([], {
      listChannels: vi.fn(async () => {
        if (mode === "error") {
          throw new ApiError({
            status: 503,
            code: "service_unavailable",
            message: "Channel directory unavailable.",
          });
        }
        if (mode === "populated") {
          return {
            items: [CH_TWISTLOOP],
            pagination: { total: 1, limit: 50, offset: 0 },
            counts_by_status: { active: 1, draft: 0, paused: 0, archived: 0 },
          };
        }
        return {
          items: [],
          pagination: { total: 0, limit: 50, offset: 0 },
          counts_by_status: { active: 0, draft: 0, paused: 0, archived: 0 },
        };
      }),
    });

    const { authApi } = renderWorkspace(api, ROUTES.OVERVIEW);

    // 503 error state with Retry recovery.
    expect(await screen.findByText("Could not load channel summary")).toBeInTheDocument();
    mode = "populated";
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("1 channel")).toBeInTheDocument();

    // Select TwistLoop, then simulate it disappearing -> safe fallback to All Channels with notice!
    await user.click(screen.getByRole("button", { name: /twistloop/i }));
    expect(await screen.findByText("/twistloop · America/New_York")).toBeInTheDocument();

    mode = "removed";
    await user.click(screen.getByRole("button", { name: "Refresh system health" }));
    expect(
      await screen.findByText(/previously selected channel is no longer available/i),
    ).toBeInTheDocument();
    expect(screen.getByText("0 channels")).toBeInTheDocument();

    // Logout clears state and redirects to Login.
    await user.click(screen.getByRole("button", { name: "Account menu" }));
    await user.click(screen.getByRole("menuitem", { name: /sign out/i }));
    await waitFor(() => expect(authApi.logout).toHaveBeenCalledTimes(1));
    expect(await screen.findByRole("heading", { level: 1, name: /sign in/i })).toBeInTheDocument();
  });

  it("handles >50 channels cleanly without mislabeling partial totals, supports server search across pages, shows inactive destinations, and exposes full admin email", async () => {
    const user = userEvent.setup();
    const page1: ChannelListItem[] = Array.from({ length: 50 }, (_, idx) => ({
      ...CH_TWISTLOOP,
      id: `10000000-0000-0000-0000-${String(idx + 1).padStart(12, "0")}`,
      slug: `brand-${idx + 1}`,
      display_name: `Brand ${idx + 1}`,
      daily_target: 1,
      destination_summary:
        idx === 0
          ? { total: 3, active: 0, pending: 2, platforms: ["facebook", "youtube"] }
          : { total: 0, active: 0, pending: 0, platforms: [] },
    }));
    const page2: ChannelListItem[] = Array.from({ length: 5 }, (_, idx) => ({
      ...CH_SIGNAL,
      id: `20000000-0000-0000-0000-${String(idx + 51).padStart(12, "0")}`,
      slug: `omega-channel-${idx + 51}`,
      display_name: `Omega Channel ${idx + 51}`,
      daily_target: 2,
      destination_summary: { total: 0, active: 0, pending: 0, platforms: [] },
    }));

    const listMock = vi.fn(async (params) => {
      if (params?.search) {
        const q = params.search.toLowerCase();
        const matches = [...page1, ...page2].filter(
          (c) => c.display_name.toLowerCase().includes(q) || c.slug.includes(q),
        );
        return {
          items: matches,
          pagination: { total: matches.length, limit: 50, offset: 0 },
          counts_by_status: { active: 50, draft: 5, paused: 0, archived: 0 },
        };
      }
      const offset = params?.offset ?? 0;
      return {
        items: offset === 0 ? page1 : page2,
        pagination: { total: 55, limit: 50, offset },
        counts_by_status: { active: 50, draft: 5, paused: 0, archived: 0 },
      };
    });

    const api = createMockChannelsApi([], { listChannels: listMock });
    renderWorkspace(api, ROUTES.OVERVIEW);

    // Exact workspace status total is 55, while partial-page summaries are explicitly scoped to 50 of 55!
    expect(await screen.findByText("55 channels")).toBeInTheDocument();
    expect(screen.getByText(/daily target \(loaded channels\)/i)).toBeInTheDocument();
    expect(screen.getByText(/destinations \(loaded channels\)/i)).toBeInTheDocument();
    expect(screen.getByText(/0 connected · 2 pending OAuth · 1 inactive/i)).toBeInTheDocument();

    // Accessible administrator email tooltip & aria-label.
    const emailEl = screen.getByLabelText("Administrator email: admin@example.invalid");
    expect(emailEl).toHaveAttribute("title", "admin@example.invalid");

    // Server-side search in ChannelSelector finds channel #55 on page 2!
    await user.click(screen.getByRole("button", { name: /channel selector: all channels/i }));
    const menu = screen.getByRole("menu", { name: "Channel selector" });
    await user.type(within(menu).getByLabelText(/search workspace channels/i), "omega-channel-55");
    expect(await within(menu).findByText("Omega Channel 55")).toBeInTheDocument();
    await user.keyboard("{Escape}");

    // Clicking Load more channels loads page 2 so all 55 channels are included!
    await user.click(screen.getByRole("button", { name: "Load more channels" }));
    expect(await screen.findByText("60 videos / day")).toBeInTheDocument();
    expect(screen.queryByText(/daily target \(loaded channels\)/i)).not.toBeInTheDocument();
  });
});
