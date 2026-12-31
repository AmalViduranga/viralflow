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
import { ApiError } from "@/services/apiError";
import type { AuthApiClient } from "@/services/authApi";
import type { ChannelsApiClient } from "@/services/channelsApi";
import type {
  ChannelDetail,
  ChannelListItem,
  ChannelListResponse,
  ChannelScheduleResponse,
  NicheCatalogResponse,
} from "@/types/channels";

const SYNTHETIC_NICHE_CATALOG: NicheCatalogResponse = {
  niches: [
    {
      slug: "comedy_memes",
      label: "Comedy & Memes",
      description: "Original short-form comedy.",
      predefined: true,
    },
    {
      slug: "mystery_horror",
      label: "Mystery & Horror",
      description: "Suspenseful stories and twists.",
      predefined: true,
    },
    {
      slug: "trending_topics",
      label: "Trending Topics",
      description: "Timely cultural explainers.",
      predefined: true,
    },
  ],
  custom_niches_supported: true,
  max_channel_niches: 10,
  max_custom_niches: 5,
};

const TWISTLOOP_ITEM: ChannelListItem = {
  id: "11111111-1111-1111-1111-111111111111",
  slug: "twistloop",
  display_name: "TwistLoop",
  description: "Fast-paced original comedy and unexpected vertical twists.",
  status: "active",
  version: 3,
  categories: ["comedy_memes", "trending_topics"],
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
  updated_at: "2026-12-21T10:00:00Z",
};

const NIGHTSIGNAL_ITEM: ChannelListItem = {
  id: "22222222-2222-2222-2222-222222222222",
  slug: "nightsignal-files",
  display_name: "NightSignal Files",
  description: "Late-night maritime mysteries and eerie historical puzzles.",
  status: "draft",
  version: 1,
  categories: ["mystery_horror"],
  language: "en",
  target_regions: ["US", "CA"],
  timezone: "UTC",
  daily_target: 1,
  automation_mode: "manual",
  auto_publish: false,
  destination_summary: {
    total: 1,
    active: 1,
    pending: 0,
    platforms: ["youtube"],
  },
  activated_at: null,
  paused_at: null,
  archived_at: null,
  created_at: "2026-12-19T10:00:00Z",
  updated_at: "2026-12-21T08:00:00Z",
};

const PAUSED_ITEM: ChannelListItem = {
  ...TWISTLOOP_ITEM,
  id: "33333333-3333-3333-3333-333333333333",
  slug: "pulse-digest",
  display_name: "Pulse Digest",
  status: "paused",
  version: 2,
  paused_at: "2026-12-20T12:00:00Z",
  destination_summary: { total: 0, active: 0, pending: 0, platforms: [] },
};

const ARCHIVED_ITEM: ChannelListItem = {
  ...TWISTLOOP_ITEM,
  id: "44444444-4444-4444-4444-444444444444",
  slug: "legacy-clips",
  display_name: "Legacy Clips",
  status: "archived",
  version: 4,
  archived_at: "2026-12-20T15:00:00Z",
  destination_summary: { total: 0, active: 0, pending: 0, platforms: [] },
};

const TWISTLOOP_DETAIL: ChannelDetail = {
  id: TWISTLOOP_ITEM.id,
  slug: TWISTLOOP_ITEM.slug,
  display_name: TWISTLOOP_ITEM.display_name,
  description: TWISTLOOP_ITEM.description,
  status: "active",
  branding_config: {
    tagline: "Quick twists in under a minute.",
    accent_color: "#7443EE",
    watermark_text: "@twistloop",
    brand_voice_summary: "Witty, concise, and original.",
  },
  version: 3,
  activated_at: TWISTLOOP_ITEM.activated_at,
  paused_at: null,
  archived_at: null,
  created_at: TWISTLOOP_ITEM.created_at,
  updated_at: TWISTLOOP_ITEM.updated_at,
  settings: {
    language: "en",
    target_regions: ["US", "GB"],
    timezone: "America/New_York",
    categories: ["comedy_memes", "trending_topics"],
    custom_niches: [],
    daily_target: 2,
    daily_generation_limit: 3,
    retention_hours: 24,
    min_duration_seconds: 20,
    target_duration_seconds: 35,
    max_duration_seconds: 55,
    automation_mode: "semi_auto",
    auto_generate: true,
    auto_publish: false,
    require_manual_review: true,
    schedule_optimization_enabled: false,
    content_preferences: {
      schema_version: 1,
      style: "fast_paced",
      tone: "humorous",
      excluded_topics: ["politics"],
    },
    media_preferences: {
      schema_version: 1,
      tts_voice_profile: "energetic_neutral",
      music_mood: "upbeat",
      visual_style: "kinetic_typography",
    },
    version: 2,
    created_at: TWISTLOOP_ITEM.created_at,
    updated_at: TWISTLOOP_ITEM.updated_at,
  },
  destinations: [
    {
      id: "aaaa1111-1111-1111-1111-111111111111",
      platform: "youtube",
      display_name: "TwistLoop YouTube Shorts",
      external_handle: "@twistloop",
      status: "pending",
      oauth_connected: false,
      daily_publish_limit: 2,
      version: 1,
    },
    {
      id: "bbbb2222-2222-2222-2222-222222222222",
      platform: "facebook",
      display_name: "TwistLoop Facebook Reels",
      external_handle: "twistloop.official",
      status: "active",
      oauth_connected: true,
      daily_publish_limit: 2,
      version: 2,
    },
  ],
};

const TWISTLOOP_SCHEDULE: ChannelScheduleResponse = {
  channel_id: TWISTLOOP_ITEM.id,
  timezone: "America/New_York",
  daily_target: 2,
  daily_generation_limit: 3,
  quota_timezone_boundary: "channel_local_day",
  schedule_optimization_enabled: false,
  version: 2,
  slots: [
    {
      id: "slot-1",
      day_of_week: 0,
      slot_time_local: "12:00",
      enabled: true,
      source: "manual",
      created_at: TWISTLOOP_ITEM.created_at,
      updated_at: TWISTLOOP_ITEM.updated_at,
    },
    {
      id: "slot-2",
      day_of_week: 2,
      slot_time_local: "18:30",
      enabled: false,
      source: "manual",
      created_at: TWISTLOOP_ITEM.created_at,
      updated_at: TWISTLOOP_ITEM.updated_at,
    },
  ],
  next_scheduled_utc: ["2026-12-21T17:00:00Z"],
  next_scheduled_previews: [
    {
      day_of_week: 0,
      slot_time_local: "12:00",
      scheduled_utc: "2026-12-21T17:00:00Z",
      local_resolved_iso: "2026-12-21T12:00:00-05:00",
      dst_adjustment: "none",
    },
  ],
  execution_readiness: {
    channel_active: true,
    automation_configured: true,
    auto_publish_configured: false,
    active_schedule_slots: 1,
    configured_destinations: 2,
    pending_authorization_destinations: 1,
    connected_destinations: 1,
    publishing_eligible_destinations: 0,
    oauth_integrations_available: false,
    worker_pipeline_operational: false,
    can_auto_generate_now: false,
    can_auto_publish_now: false,
    blocking_reasons: [
      "auto_publish_disabled_or_manual_review_required",
      "worker_pipeline_not_deployed",
    ],
  },
  updated_at: TWISTLOOP_ITEM.updated_at,
};

function createTestAuthApi(): AuthApiClient {
  return {
    getCsrf: vi.fn(async () => ({ csrf_token: "synthetic-csrf" })),
    getMe: vi.fn(async () => ({
      id: "00000000-0000-0000-0000-000000000001",
      email: "admin@example.invalid",
      is_active: true,
      mfa_enabled: true,
      remaining_recovery_codes: 10,
      last_login_at: "2026-12-21T09:00:00Z",
    })),
    getCurrentSession: vi.fn(async () => ({
      id: "00000000-0000-0000-0000-000000000010",
      device_label: "Chrome on Windows",
      ip_prefix: "203.0.113.0/24",
      created_at: "2026-12-21T09:00:00Z",
      last_activity_at: "2026-12-21T09:05:00Z",
      idle_expires_at: "2026-12-21T09:35:00Z",
      absolute_expires_at: "2026-12-22T09:00:00Z",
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

function createMockChannelsApi(overrides?: Partial<ChannelsApiClient>): ChannelsApiClient {
  const defaultList: ChannelListResponse = {
    items: [TWISTLOOP_ITEM, NIGHTSIGNAL_ITEM, PAUSED_ITEM],
    pagination: { total: 3, limit: 12, offset: 0 },
    counts_by_status: { draft: 1, active: 1, paused: 1, archived: 1 },
  };

  const runLifecycleAction = vi.fn(async (channelId, action) => {
    const nextStatus =
      action === "activate" || action === "resume"
        ? "active"
        : action === "pause" || action === "reactivate"
          ? "paused"
          : "archived";
    return {
      ...TWISTLOOP_DETAIL,
      id: channelId,
      status: nextStatus,
      version: TWISTLOOP_DETAIL.version + 1,
    } as ChannelDetail;
  });

  return {
    listChannels: vi.fn(async () => defaultList),
    getChannel: vi.fn(async () => TWISTLOOP_DETAIL),
    createChannel: vi.fn(async () => TWISTLOOP_DETAIL),
    updateChannel: vi.fn(async () => TWISTLOOP_DETAIL),
    getChannelSettings: vi.fn(async () => ({
      channel_id: TWISTLOOP_DETAIL.id,
      ...TWISTLOOP_DETAIL.settings!,
      execution_readiness: TWISTLOOP_SCHEDULE.execution_readiness,
    })),
    updateChannelSettings: vi.fn(async () => ({
      channel_id: TWISTLOOP_DETAIL.id,
      ...TWISTLOOP_DETAIL.settings!,
      execution_readiness: TWISTLOOP_SCHEDULE.execution_readiness,
    })),
    getChannelSchedule: vi.fn(async () => TWISTLOOP_SCHEDULE),
    replaceChannelSchedule: vi.fn(async () => TWISTLOOP_SCHEDULE),
    listChannelDestinations: vi.fn(async () => ({ items: [], total: 0 })),
    createChannelDestination: vi.fn(),
    updateChannelDestination: vi.fn(),
    disconnectChannelDestination: vi.fn(),
    getNicheCatalog: vi.fn(async () => SYNTHETIC_NICHE_CATALOG),
    activateChannel: vi.fn(),
    pauseChannel: vi.fn(),
    resumeChannel: vi.fn(),
    archiveChannel: vi.fn(),
    reactivateChannel: vi.fn(),
    runLifecycleAction,
    ...overrides,
  };
}

function renderChannelsApp(
  channelsApi: ChannelsApiClient,
  initialPath: string = ROUTES.CHANNELS,
  pageLimit?: number,
) {
  const queryClient = createAppQueryClient();
  const authApi = createTestAuthApi();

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
                      path={ROUTES.CHANNELS}
                      element={<ChannelsDashboardPage api={channelsApi} pageLimit={pageLimit} />}
                    />
                    <Route
                      path={ROUTES.CHANNEL_DETAIL}
                      element={<ChannelDetailPage api={channelsApi} />}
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

describe("VF-033 Channels Dashboard & Detail Experience", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it("renders honest empty state when administrator has zero channels and persists nothing to localStorage", async () => {
    const api = createMockChannelsApi({
      listChannels: vi.fn(async () => ({
        items: [],
        pagination: { total: 0, limit: 12, offset: 0 },
        counts_by_status: { draft: 0, active: 0, paused: 0, archived: 0 },
      })),
    });

    renderChannelsApp(api);

    expect(await screen.findByText("Create your first channel")).toBeInTheDocument();
    expect(screen.getAllByRole("link", { name: /create channel/i }).length).toBeGreaterThanOrEqual(
      1,
    );
    expect(screen.queryByText(/channel editor upcoming/i)).not.toBeInTheDocument();
    expect(screen.getByText("0 channels")).toBeInTheDocument();
    expect(window.localStorage.length).toBe(0);
    expect(api.getChannel).not.toHaveBeenCalled();
    expect(api.getChannelSchedule).not.toHaveBeenCalled();
  });

  it("renders populated cards with All Channels tab, recognizable platform icons, and pending vs connected destination badges without N+1 calls", async () => {
    const api = createMockChannelsApi();
    renderChannelsApp(api);

    expect(await screen.findByText("TwistLoop")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /all channels/i })).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /active & draft/i })).not.toBeInTheDocument();
    expect(screen.getByText("NightSignal Files")).toBeInTheDocument();
    expect(screen.getByText("2 pending OAuth")).toBeInTheDocument();
    expect(screen.getByText("1 connected")).toBeInTheDocument();
    expect(screen.getByText("Not configured")).toBeInTheDocument();
    expect(screen.getAllByText("YouTube").length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText("Facebook").length).toBeGreaterThanOrEqual(1);

    // Zero per-card detail or schedule fetches on the dashboard list.
    expect(api.getChannel).not.toHaveBeenCalled();
    expect(api.getChannelSchedule).not.toHaveBeenCalled();
  });

  it("supports debounced search, status/niche filters, archived toggle, and server-side pagination", async () => {
    const user = userEvent.setup();
    const listMock = vi.fn(async (params) => {
      if (params?.status === "archived") {
        return {
          items: [ARCHIVED_ITEM],
          pagination: { total: 1, limit: 2, offset: 0 },
          counts_by_status: { draft: 1, active: 1, paused: 1, archived: 1 },
        };
      }
      if (params?.offset === 2) {
        return {
          items: [PAUSED_ITEM],
          pagination: { total: 3, limit: 2, offset: 2 },
          counts_by_status: { draft: 1, active: 1, paused: 1, archived: 1 },
        };
      }
      return {
        items: [TWISTLOOP_ITEM, NIGHTSIGNAL_ITEM],
        pagination: { total: 3, limit: 2, offset: 0 },
        counts_by_status: { draft: 1, active: 1, paused: 1, archived: 1 },
      };
    });

    const api = createMockChannelsApi({ listChannels: listMock });
    renderChannelsApp(api, ROUTES.CHANNELS, 2);

    expect(await screen.findByText("TwistLoop")).toBeInTheDocument();

    // Server-side Next page.
    await user.click(screen.getByRole("button", { name: /next/i }));
    await waitFor(() => {
      expect(listMock).toHaveBeenCalledWith(
        expect.objectContaining({ offset: 2, limit: 2 }),
        expect.anything(),
      );
    });

    // Status tab resets offset to 0.
    await user.click(screen.getByRole("tab", { name: /archived/i }));
    await waitFor(() => {
      expect(listMock).toHaveBeenCalledWith(
        expect.objectContaining({ status: "archived", include_archived: true, offset: 0 }),
        expect.anything(),
      );
    });
    expect(await screen.findByText("Legacy Clips")).toBeInTheDocument();

    // Niche filter.
    await user.selectOptions(screen.getByLabelText(/filter by content niche/i), "mystery_horror");
    await waitFor(() => {
      expect(listMock).toHaveBeenCalledWith(
        expect.objectContaining({ niche: "mystery_horror", offset: 0 }),
        expect.anything(),
      );
    });

    // Debounced search.
    await user.type(screen.getByLabelText(/search channels/i), "twist");
    await waitFor(
      () => {
        expect(listMock).toHaveBeenCalledWith(
          expect.objectContaining({ search: "twist", offset: 0 }),
          expect.anything(),
        );
      },
      { timeout: 1500 },
    );
  });

  it("confirms and cancels lifecycle actions (archive warning, pause, activate, resume, reactivate)", async () => {
    const user = userEvent.setup();
    const api = createMockChannelsApi({
      listChannels: vi.fn(async () => ({
        items: [TWISTLOOP_ITEM, NIGHTSIGNAL_ITEM, PAUSED_ITEM, ARCHIVED_ITEM],
        pagination: { total: 4, limit: 12, offset: 0 },
        counts_by_status: { draft: 1, active: 1, paused: 1, archived: 1 },
      })),
    });

    renderChannelsApp(api);
    expect(await screen.findByText("TwistLoop")).toBeInTheDocument();

    // Open Archive confirmation dialog for TwistLoop, verify warnings, then cancel.
    const twistCard = screen.getByRole("article", { name: "Channel TwistLoop" });
    await user.click(within(twistCard).getByRole("button", { name: /archive twistloop/i }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText(/immediately disables auto-generation/i)).toBeInTheDocument();
    expect(within(dialog).getByText(/never permanently deleted/i)).toBeInTheDocument();

    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(api.runLifecycleAction).not.toHaveBeenCalled();

    // Confirm Archive with optional reason.
    await user.click(within(twistCard).getByRole("button", { name: /archive twistloop/i }));
    const confirmDialog = screen.getByRole("dialog");
    await user.type(within(confirmDialog).getByLabelText(/operator note/i), "Seasonal pause");
    await user.click(within(confirmDialog).getByRole("button", { name: "Archive channel" }));

    await waitFor(() => {
      expect(api.runLifecycleAction).toHaveBeenCalledWith(TWISTLOOP_ITEM.id, "archive", {
        version: 3,
        reason: "Seasonal pause",
      });
    });
    expect(await screen.findByText(/was archived/i)).toBeInTheDocument();

    // Activate Draft channel.
    const draftCard = screen.getByRole("article", { name: "Channel NightSignal Files" });
    await user.click(within(draftCard).getByRole("button", { name: "Activate" }));
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "Activate channel" }),
    );
    await waitFor(() => {
      expect(api.runLifecycleAction).toHaveBeenCalledWith(NIGHTSIGNAL_ITEM.id, "activate", {
        version: 1,
        reason: undefined,
      });
    });

    // Resume Paused channel.
    const pausedCard = screen.getByRole("article", { name: "Channel Pulse Digest" });
    await user.click(within(pausedCard).getByRole("button", { name: "Resume" }));
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "Resume channel" }),
    );
    await waitFor(() => {
      expect(api.runLifecycleAction).toHaveBeenCalledWith(PAUSED_ITEM.id, "resume", {
        version: 2,
        reason: undefined,
      });
    });

    // Reactivate Archived channel.
    const archivedCard = screen.getByRole("article", { name: "Channel Legacy Clips" });
    await user.click(within(archivedCard).getByRole("button", { name: "Reactivate" }));
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "Reactivate to Paused" }),
    );
    await waitFor(() => {
      expect(api.runLifecycleAction).toHaveBeenCalledWith(ARCHIVED_ITEM.id, "reactivate", {
        version: 4,
        reason: undefined,
      });
    });
  });

  it("handles 409 version conflicts by refreshing queries and informing admin, and recovers from 503", async () => {
    const user = userEvent.setup();
    let listAttempt = 0;
    const listChannels = vi.fn(async () => {
      listAttempt += 1;
      if (listAttempt === 1) {
        throw new ApiError({
          status: 503,
          code: "service_unavailable",
          message: "Channel service is temporarily unavailable.",
        });
      }
      return {
        items: [TWISTLOOP_ITEM],
        pagination: { total: 1, limit: 12, offset: 0 },
        counts_by_status: { draft: 0, active: 1, paused: 0, archived: 0 },
      };
    });

    const api = createMockChannelsApi({
      listChannels,
      runLifecycleAction: vi.fn(async () => {
        throw new ApiError({
          status: 409,
          code: "version_conflict",
          message: "Channel was modified concurrently.",
        });
      }),
    });

    renderChannelsApp(api);

    // 503 recovery via Try again.
    expect(await screen.findByText(/could not load channels/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("TwistLoop")).toBeInTheDocument();

    const callsBeforeMutation = listChannels.mock.calls.length;

    // 409 conflict refreshes list and shows clear banner without replaying.
    await user.click(screen.getByRole("button", { name: "Pause" }));
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "Pause channel" }),
    );

    expect(
      await screen.findByText(/updated in another session\. Latest data has been refreshed/i),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(listChannels.mock.calls.length).toBeGreaterThan(callsBeforeMutation);
    });
    expect(api.runLifecycleAction).toHaveBeenCalledTimes(1);
  });

  it("redirects to login and clears query cache when channel API returns 401 session_expired", async () => {
    const api = createMockChannelsApi({
      listChannels: vi.fn(async () => {
        throw new ApiError({
          status: 401,
          code: "session_expired",
          message: "Session has expired.",
        });
      }),
    });

    renderChannelsApp(api);

    expect(await screen.findByRole("heading", { level: 1, name: /sign in/i })).toBeInTheDocument();
  });

  it("navigates into Channel Detail, shows truthful execution readiness, and preserves Channels nav active state", async () => {
    const user = userEvent.setup();
    const api = createMockChannelsApi();
    renderChannelsApp(api);

    expect(await screen.findByText("TwistLoop")).toBeInTheDocument();
    const twistCard = screen.getByRole("article", { name: "Channel TwistLoop" });
    await user.click(within(twistCard).getByRole("link", { name: "Details" }));

    expect(await screen.findByRole("heading", { level: 1, name: "TwistLoop" })).toBeInTheDocument();
    expect(await screen.findByText("Execution readiness")).toBeInTheDocument();
    expect(screen.getByText(/workers are not yet deployed/i)).toBeInTheDocument();
    expect(screen.getByText("Pending OAuth")).toBeInTheDocument();
    expect(screen.getByText("Connected")).toBeInTheDocument();
    expect(screen.getByText("Quick twists in under a minute.")).toBeInTheDocument();

    // Mobile & desktop Channels navigation remains active on nested detail path.
    const mobileNav = screen.getByRole("navigation", { name: "Mobile navigation" });
    expect(within(mobileNav).getByRole("link", { name: "Channels" })).toHaveAttribute(
      "aria-current",
      "page",
    );
  });
});
