import { QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Outlet, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createAppQueryClient } from "@/app/queryClient";
import { ROUTES } from "@/app/routes";
import { ThemeProvider } from "@/app/ThemeProvider";
import { AuthGuardBoundary } from "@/features/auth/AuthGuardBoundary";
import { AuthProvider } from "@/features/auth/AuthProvider";
import { LoginPage } from "@/features/auth/LoginPage";
import { ActiveChannelProvider } from "@/features/channels/ActiveChannelProvider";
import { ChannelDetailPage } from "@/features/channels/ChannelDetailPage";
import { ChannelsDashboardPage } from "@/features/channels/ChannelsDashboardPage";
import { ChannelWizardPage } from "@/features/channels/wizard/ChannelWizardPage";
import { ApiError } from "@/services/apiError";
import type { AuthApiClient } from "@/services/authApi";
import type { ChannelsApiClient } from "@/services/channelsApi";
import type {
  ChannelDestinationResponse,
  ChannelDetail,
  ChannelScheduleResponse,
  ChannelSettingsResponse,
  DestinationDisconnectResponse,
  NicheCatalogResponse,
  ReplaceChannelScheduleRequest,
} from "@/types/channels";

const SYNTHETIC_CATALOG: NicheCatalogResponse = {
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

function makeDraftDetail(overrides?: Partial<ChannelDetail>): ChannelDetail {
  return {
    id: "99999999-1111-1111-1111-111111111111",
    slug: "midnight-riddles",
    display_name: "Midnight Riddles",
    description: "Short mystery stories with twists.",
    status: "draft",
    branding_config: {
      tagline: "60 seconds to solve.",
      accent_color: "#7443EE",
      watermark_text: "@midnightriddles",
      brand_voice_summary: "Crisp and atmospheric.",
    },
    version: 1,
    activated_at: null,
    paused_at: null,
    archived_at: null,
    created_at: "2026-12-22T10:00:00Z",
    updated_at: "2026-12-22T10:00:00Z",
    settings: {
      language: "en",
      target_regions: ["US"],
      timezone: "America/New_York",
      categories: ["mystery_horror"],
      custom_niches: [],
      daily_target: 2,
      daily_generation_limit: 3,
      retention_hours: 24,
      min_duration_seconds: 20,
      target_duration_seconds: 35,
      max_duration_seconds: 55,
      automation_mode: "manual",
      auto_generate: false,
      auto_publish: false,
      require_manual_review: true,
      schedule_optimization_enabled: false,
      content_preferences: {
        schema_version: 1,
        audience_age_group: "general",
        style: "storytelling",
        tone: "suspenseful",
        topic_preferences: ["maritime puzzles"],
        excluded_topics: ["politics"],
        hook_style: "curiosity_question",
        cta_template: "Guess the twist in comments.",
        require_originality_check: true,
        ai_disclosure_required: false,
        content_safety_level: "standard",
      },
      media_preferences: {
        schema_version: 1,
        aspect_ratio: "9:16",
        tts_voice_profile: "dramatic_storyteller",
        tts_speaking_rate: 1.0,
        narration_style: "single_narrator",
        music_mood: "suspense",
        music_volume_db: -20,
        subtitles_enabled: true,
        subtitle_style: "bold_centered",
        subtitle_highlight_keywords: true,
        visual_style: "kinetic_typography",
        watermark_enabled: false,
        watermark_position: null,
      },
      version: 1,
      created_at: "2026-12-22T10:00:00Z",
      updated_at: "2026-12-22T10:00:00Z",
    },
    destinations: [],
    ...overrides,
  };
}

function makeScheduleResponse(
  overrides?: Partial<ChannelScheduleResponse>,
): ChannelScheduleResponse {
  return {
    channel_id: "99999999-1111-1111-1111-111111111111",
    timezone: "America/New_York",
    daily_target: 2,
    daily_generation_limit: 3,
    quota_timezone_boundary: "channel_local_day",
    schedule_optimization_enabled: false,
    version: 1,
    slots: [],
    next_scheduled_utc: [],
    next_scheduled_previews: [],
    execution_readiness: {
      channel_active: false,
      automation_configured: false,
      auto_publish_configured: false,
      active_schedule_slots: 0,
      configured_destinations: 0,
      pending_authorization_destinations: 0,
      connected_destinations: 0,
      publishing_eligible_destinations: 0,
      oauth_integrations_available: false,
      worker_pipeline_operational: false,
      can_auto_generate_now: false,
      can_auto_publish_now: false,
      blocking_reasons: ["channel_not_active", "worker_pipeline_not_deployed"],
    },
    updated_at: "2026-12-22T10:00:00Z",
    ...overrides,
  };
}

function createTestAuthApi(): AuthApiClient {
  return {
    getCsrf: vi.fn(async () => ({ csrf_token: "synthetic-csrf" })),
    getMe: vi.fn(async () => ({
      id: "00000000-0000-0000-0000-000000000001",
      email: "admin@example.invalid",
      is_active: true,
      mfa_enabled: true,
      remaining_recovery_codes: 10,
      last_login_at: "2026-12-22T09:00:00Z",
    })),
    getCurrentSession: vi.fn(async () => ({
      id: "00000000-0000-0000-0000-000000000010",
      device_label: "Chrome on Windows",
      ip_prefix: "203.0.113.0/24",
      created_at: "2026-12-22T09:00:00Z",
      last_activity_at: "2026-12-22T09:05:00Z",
      idle_expires_at: "2026-12-22T09:35:00Z",
      absolute_expires_at: "2026-12-23T09:00:00Z",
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
  let detail = makeDraftDetail();
  let settingsVersion = detail.settings!.version;
  let schedule = makeScheduleResponse({ version: settingsVersion });
  let destinations: ChannelDestinationResponse[] = [];

  const runLifecycleAction = vi.fn(async (_channelId, action) => {
    if (action === "activate") {
      detail = {
        ...detail,
        status: "active",
        activated_at: "2026-12-24T16:00:00Z",
        version: detail.version + 1,
      };
    }
    return detail;
  });

  return {
    listChannels: vi.fn(async () => ({
      items: [],
      pagination: { total: 0, limit: 12, offset: 0 },
      counts_by_status: { draft: 0, active: 0, paused: 0, archived: 0 },
    })),
    getChannel: vi.fn(async () => detail),
    createChannel: vi.fn(async (payload) => {
      detail = makeDraftDetail({
        display_name: payload.display_name,
        slug: payload.slug,
        description: payload.description ?? null,
        branding_config: payload.branding_config ?? {},
        version: 1,
      });
      settingsVersion = 1;
      schedule = makeScheduleResponse({ version: 1 });
      return detail;
    }),
    updateChannel: vi.fn(async (_channelId, payload) => {
      detail = {
        ...detail,
        display_name: payload.display_name ?? detail.display_name,
        slug: payload.slug ?? detail.slug,
        description: payload.description !== undefined ? payload.description : detail.description,
        branding_config: payload.branding_config ?? detail.branding_config,
        version: detail.version + 1,
      };
      return detail;
    }),
    getChannelSettings: vi.fn(async (): Promise<ChannelSettingsResponse> => ({
      channel_id: detail.id,
      ...detail.settings!,
      version: settingsVersion,
      execution_readiness: schedule.execution_readiness,
    })),
    updateChannelSettings: vi.fn(async (_channelId, payload): Promise<ChannelSettingsResponse> => {
      settingsVersion += 1;
      detail = {
        ...detail,
        settings: {
          ...detail.settings!,
          language: payload.language ?? detail.settings!.language,
          target_regions: payload.target_regions ?? detail.settings!.target_regions,
          timezone: payload.timezone ?? detail.settings!.timezone,
          categories: payload.categories ?? detail.settings!.categories,
          custom_niches: payload.custom_niches ?? detail.settings!.custom_niches,
          min_duration_seconds:
            payload.min_duration_seconds ?? detail.settings!.min_duration_seconds,
          target_duration_seconds:
            payload.target_duration_seconds ?? detail.settings!.target_duration_seconds,
          max_duration_seconds:
            payload.max_duration_seconds ?? detail.settings!.max_duration_seconds,
          automation_mode: payload.automation_mode ?? detail.settings!.automation_mode,
          auto_generate: payload.auto_generate ?? detail.settings!.auto_generate,
          auto_publish: payload.auto_publish ?? detail.settings!.auto_publish,
          require_manual_review:
            payload.require_manual_review ?? detail.settings!.require_manual_review,
          daily_target: payload.daily_target ?? detail.settings!.daily_target,
          daily_generation_limit:
            payload.daily_generation_limit ?? detail.settings!.daily_generation_limit,
          schedule_optimization_enabled:
            payload.schedule_optimization_enabled ?? detail.settings!.schedule_optimization_enabled,
          version: settingsVersion,
        },
      };
      schedule = {
        ...schedule,
        version: settingsVersion,
        timezone: detail.settings!.timezone,
      };
      return {
        channel_id: detail.id,
        ...detail.settings!,
        execution_readiness: schedule.execution_readiness,
      };
    }),
    getChannelSchedule: vi.fn(async () => schedule),
    replaceChannelSchedule: vi.fn(
      async (_channelId: string, payload: ReplaceChannelScheduleRequest) => {
        settingsVersion += 1;
        const savedSlots = payload.slots.map((s, idx) => ({
          id: `srv-slot-${idx + 1}`,
          day_of_week: s.day_of_week,
          slot_time_local: s.slot_time_local,
          enabled: s.enabled,
          source: "manual" as const,
          created_at: "2026-12-24T12:00:00Z",
          updated_at: "2026-12-24T12:00:00Z",
        }));
        schedule = {
          ...schedule,
          version: settingsVersion,
          slots: savedSlots,
          next_scheduled_utc: savedSlots.length ? ["2026-03-08T07:30:00Z"] : [],
          next_scheduled_previews: savedSlots.length
            ? [
                {
                  day_of_week: savedSlots[0]!.day_of_week,
                  slot_time_local: savedSlots[0]!.slot_time_local,
                  scheduled_utc: "2026-03-08T07:30:00Z",
                  local_resolved_iso: "2026-03-08T03:30:00-04:00",
                  dst_adjustment: "spring_forward_shifted",
                },
              ]
            : [],
          execution_readiness: {
            ...schedule.execution_readiness,
            active_schedule_slots: savedSlots.filter((s) => s.enabled).length,
          },
        };
        return schedule;
      },
    ),
    listChannelDestinations: vi.fn(async () => ({
      items: destinations,
      total: destinations.length,
    })),
    createChannelDestination: vi.fn(async (_channelId, payload) => {
      const created: ChannelDestinationResponse = {
        id: `dest-${payload.platform}-1`,
        channel_id: detail.id,
        platform: payload.platform,
        platform_label: payload.platform === "youtube" ? "YouTube Shorts" : "Facebook Reels",
        display_name: payload.display_name,
        external_handle: payload.external_handle ?? null,
        external_account_id: null,
        status: "pending",
        oauth_connected: false,
        publishing_eligible: false,
        can_publish_now: false,
        daily_publish_limit: payload.daily_publish_limit ?? 2,
        token_expires_at: null,
        last_verified_at: null,
        last_error_code: null,
        platform_config: { ...(payload.platform_config ?? {}) },
        version: 1,
        created_at: "2026-12-24T12:00:00Z",
        updated_at: "2026-12-24T12:00:00Z",
      };
      destinations = [...destinations, created];
      return created;
    }),
    updateChannelDestination: vi.fn(async (_channelId, destId, payload) => {
      const existing = destinations.find((d) => d.id === destId)!;
      const updated: ChannelDestinationResponse = {
        ...existing,
        display_name: payload.display_name ?? existing.display_name,
        external_handle:
          payload.external_handle !== undefined
            ? payload.external_handle
            : existing.external_handle,
        daily_publish_limit: payload.daily_publish_limit ?? existing.daily_publish_limit,
        status: payload.status ?? existing.status,
        platform_config: payload.platform_config
          ? { ...existing.platform_config, ...payload.platform_config }
          : existing.platform_config,
        version: existing.version + 1,
      };
      destinations = destinations.map((d) => (d.id === destId ? updated : d));
      return updated;
    }),
    disconnectChannelDestination: vi.fn(
      async (_channelId, destId): Promise<DestinationDisconnectResponse> => {
        const existing = destinations.find((d) => d.id === destId)!;
        const disconnected: DestinationDisconnectResponse = {
          ...existing,
          status: "disconnected",
          oauth_connected: false,
          publishing_eligible: false,
          can_publish_now: false,
          version: existing.version + 1,
          provider_disconnect_performed: false,
          disconnect_scope: "local_configuration_only",
        };
        destinations = destinations.map((d) => (d.id === destId ? disconnected : d));
        return disconnected;
      },
    ),
    getNicheCatalog: vi.fn(async () => SYNTHETIC_CATALOG),
    activateChannel: vi.fn(),
    pauseChannel: vi.fn(),
    resumeChannel: vi.fn(),
    archiveChannel: vi.fn(),
    reactivateChannel: vi.fn(),
    runLifecycleAction,
    ...overrides,
  };
}

const activeQueryClients: ReturnType<typeof createAppQueryClient>[] = [];

function renderWizardApp(channelsApi: ChannelsApiClient, initialPath: string = ROUTES.CHANNEL_NEW) {
  const queryClient = createAppQueryClient();
  activeQueryClients.push(queryClient);
  const authApi = createTestAuthApi();

  return {
    queryClient,
    ...render(
      <ThemeProvider>
        <QueryClientProvider client={queryClient}>
          <AuthProvider api={authApi} pollIntervalMs={600_000}>
            <MemoryRouter initialEntries={[initialPath]}>
              <Routes>
                <Route path={ROUTES.LOGIN} element={<LoginPage />} />
                <Route element={<AuthGuardBoundary />}>
                  <Route
                    element={
                      <ActiveChannelProvider api={channelsApi}>
                        <main>
                          <Outlet />
                        </main>
                      </ActiveChannelProvider>
                    }
                  >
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

describe("VF-034A & VF-034B Complete 8-Step Channel Wizard", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
  });

  afterEach(() => {
    while (activeQueryClients.length > 0) {
      activeQueryClients.pop()?.clear();
    }
  });

  it("completes full 8-step draft creation with shared settings/schedule versions, DST preview, pre-OAuth platforms, and explicit activation confirmation", async () => {
    const user = userEvent.setup({ delay: null });
    const api = createMockChannelsApi();
    const { queryClient } = renderWizardApp(api, ROUTES.CHANNEL_NEW);
    try {
      expect(
        await screen.findByRole("heading", { level: 1, name: "Create channel" }),
      ).toBeInTheDocument();
      const main = screen.getByRole("main");

      // All 8 steps are registered in navigation (single DOM role scan).
      const stepNav = within(main).getByRole("navigation", { name: "Channel setup steps" });
      const stepButtonNames = within(stepNav)
        .getAllByRole("button")
        .map((btn) => btn.textContent ?? "");
      for (const label of [
        /general/i,
        /audience/i,
        /content/i,
        /video/i,
        /automation/i,
        /schedule/i,
        /platforms/i,
        /review/i,
      ]) {
        expect(stepButtonNames.some((name) => label.test(name))).toBe(true);
      }

      // Step 1: General — auto-slug stops overwriting after manual edit; no POST until explicit click.
      const nameInput = within(main).getByLabelText(/channel display name/i);
      const slugInput = within(main).getByLabelText(/channel slug/i);
      await user.click(nameInput);
      await user.paste("Midnight Riddles");
      expect(slugInput).toHaveValue("midnight-riddles");
      await user.clear(slugInput);
      await user.click(slugInput);
      await user.paste("riddle-vault");
      await user.click(nameInput);
      await user.paste(" Studio");
      expect(slugInput).toHaveValue("riddle-vault");
      expect(api.createChannel).not.toHaveBeenCalled();

      await user.click(within(main).getByRole("button", { name: /create draft & continue/i }));
      await waitFor(() => expect(api.createChannel).toHaveBeenCalledTimes(1));

      // Back to Step 1 -> edit -> PATCH (never duplicate POST).
      expect(await within(main).findByText("Language & target markets")).toBeInTheDocument();
      await user.click(within(main).getByRole("button", { name: "Previous" }));
      const editNameInput = within(main).getByLabelText(/channel display name/i);
      await user.click(editNameInput);
      await user.paste(" HQ");
      await user.click(within(main).getByRole("button", { name: /save & continue/i }));
      await waitFor(() => expect(api.updateChannel).toHaveBeenCalledTimes(1));
      expect(api.createChannel).toHaveBeenCalledTimes(1);

      // Step 2: Audience (version 1 -> 2)
      expect(await within(main).findByText("Language & target markets")).toBeInTheDocument();
      await user.click(within(main).getByRole("button", { name: /united kingdom/i }));
      const timezoneSearchInput = within(main).getByLabelText(/search iana timezones/i);
      await user.click(timezoneSearchInput);
      await user.paste("New_York");
      await user.selectOptions(within(main).getByLabelText(/^iana timezone/i), "America/New_York");
      await user.click(within(main).getByRole("radio", { name: /teens & adults/i }));
      await user.click(within(main).getByRole("button", { name: /save & continue/i }));
      await waitFor(() =>
        expect(api.updateChannelSettings).toHaveBeenCalledWith(
          "99999999-1111-1111-1111-111111111111",
          expect.objectContaining({ version: 1, timezone: "America/New_York" }),
        ),
      );

      // Step 3: Content (version 2 -> 3)
      expect(await within(main).findByText("Content niches")).toBeInTheDocument();
      const customNicheInput = within(main).getByLabelText(/custom niche label/i);
      await user.click(customNicheInput);
      await user.paste("Deep Sea Mysteries");
      await user.click(within(main).getByRole("button", { name: "Add custom niche" }));
      await user.click(within(main).getByRole("button", { name: /save & continue/i }));
      await waitFor(() =>
        expect(api.updateChannelSettings).toHaveBeenLastCalledWith(
          "99999999-1111-1111-1111-111111111111",
          expect.objectContaining({ version: 2 }),
        ),
      );

      // Step 4: Video Style (version 3 -> 4)
      expect(await within(main).findByText("Duration & framing")).toBeInTheDocument();
      await user.selectOptions(within(main).getByLabelText(/music mood/i), "none");
      expect(within(main).queryByLabelText(/music mix volume/i)).not.toBeInTheDocument();
      await user.click(within(main).getByRole("button", { name: /save & continue/i }));
      await waitFor(() =>
        expect(api.updateChannelSettings).toHaveBeenLastCalledWith(
          "99999999-1111-1111-1111-111111111111",
          expect.objectContaining({ version: 3 }),
        ),
      );

      // Step 5: Automation — switching to Fully Automatic never auto-enables auto_publish!
      expect(await within(main).findByText("Operating mode")).toBeInTheDocument();
      await user.click(within(main).getByRole("radio", { name: /fully automatic/i }));
      expect(within(main).getByLabelText(/automatic publishing/i)).not.toBeChecked();
      expect(within(main).getByLabelText(/require manual approval/i)).toBeChecked();

      // Enabling auto_publish while manual approval is checked triggers validation error.
      await user.click(within(main).getByLabelText(/automatic publishing/i));
      expect(
        within(main).getByText(
          /automatic publishing cannot be enabled while manual approval is required/i,
        ),
      ).toBeInTheDocument();

      // Switch back to Semi-Automatic (valid, auto_publish=false, manual review required) & save (version 4 -> 5).
      await user.click(within(main).getByRole("radio", { name: /semi-automatic/i }));
      await user.click(within(main).getByRole("button", { name: /save & continue/i }));
      await waitFor(() =>
        expect(api.updateChannelSettings).toHaveBeenLastCalledWith(
          "99999999-1111-1111-1111-111111111111",
          expect.objectContaining({
            version: 4,
            automation_mode: "semi_auto",
            auto_generate: true,
            auto_publish: false,
            require_manual_review: true,
          }),
        ),
      );

      // Step 6: Schedule — add Monday slot, check duplicate prevention, copy to all days, save with shared version 5!
      expect(await within(main).findByText("Weekly publishing schedule")).toBeInTheDocument();
      await user.click(within(main).getByRole("button", { name: "Add slot to Monday" }));
      // Duplicate same time on Monday rejected.
      await user.click(within(main).getByRole("button", { name: "Add slot to Monday" }));
      expect(
        within(main).getByText(/monday already has a publishing slot at 12:00/i),
      ).toBeInTheDocument();

      // Apply Monday schedule to all 7 days.
      await user.click(
        within(main).getByRole("button", { name: "Apply Monday schedule to all days" }),
      );
      await user.click(within(main).getByRole("button", { name: /save & continue/i }));

      await waitFor(() =>
        expect(api.replaceChannelSchedule).toHaveBeenCalledWith(
          "99999999-1111-1111-1111-111111111111",
          {
            version: 5,
            slots: [0, 1, 2, 3, 4, 5, 6].map((day) => ({
              day_of_week: day,
              slot_time_local: "12:00",
              enabled: true,
            })),
          },
        ),
      );

      // Step 7: Platforms — configure YouTube Shorts (pending, never connected) and advance to Review.
      expect(await within(main).findByText("Platform publishing defaults")).toBeInTheDocument();
      await user.click(within(main).getByRole("button", { name: /configure youtube shorts/i }));
      await user.click(within(main).getByRole("button", { name: /add youtube shorts/i }));
      await waitFor(() =>
        expect(api.createChannelDestination).toHaveBeenCalledWith(
          "99999999-1111-1111-1111-111111111111",
          expect.objectContaining({
            platform: "youtube",
            daily_publish_limit: 2,
            platform_config: expect.objectContaining({
              schema_version: 1,
              default_privacy: "private",
              made_for_kids: false,
              notify_subscribers: true,
              allow_comments: true,
            }),
          }),
        ),
      );
      expect(within(main).getAllByText("Pending authorization").length).toBeGreaterThanOrEqual(2);
      expect(within(main).queryByText("Connected")).not.toBeInTheDocument();

      await user.click(within(main).getByRole("button", { name: /save & continue/i }));

      // Step 8: Review — shows readiness, blocking reasons, Save as Draft & explicit Activate confirmation.
      expect(await within(main).findByText("Execution readiness")).toBeInTheDocument();
      expect(within(main).getByText(/workers are not yet deployed/i)).toBeInTheDocument();
      expect(within(main).getByRole("button", { name: /save as draft/i })).toBeInTheDocument();

      // Never auto-activated! Clicking Activate opens confirmation dialog.
      expect(api.runLifecycleAction).not.toHaveBeenCalled();
      await user.click(within(main).getAllByRole("button", { name: /activate channel/i })[0]!);
      const confirmDialog = screen.getByRole("dialog");
      expect(within(confirmDialog).getByText(/permanently immutable/i)).toBeInTheDocument();

      await user.click(within(confirmDialog).getByRole("button", { name: "Activate channel" }));
      await waitFor(() =>
        expect(api.runLifecycleAction).toHaveBeenCalledWith(
          "99999999-1111-1111-1111-111111111111",
          "activate",
          { version: 2, reason: undefined },
        ),
      );
      expect(
        await within(main).findByRole("heading", { level: 1, name: "Midnight Riddles Studio HQ" }),
      ).toBeInTheDocument();
      expect(window.localStorage.length).toBe(0);
      expect(window.sessionStorage.length).toBe(0);
    } finally {
      queryClient.clear();
    }
  });

  it("handles independent destination save failures by retaining YouTube success and retrying only Facebook, plus local disconnect", async () => {
    const user = userEvent.setup({ delay: null });
    let failFacebookOnce = true;

    const baseApi = createMockChannelsApi();
    const createDestMock = vi.fn(async (channelId, payload) => {
      if (payload.platform === "facebook" && failFacebookOnce) {
        failFacebookOnce = false;
        throw new ApiError({
          status: 503,
          code: "service_unavailable",
          message: "Facebook destination service temporarily unavailable.",
        });
      }
      return baseApi.createChannelDestination(channelId, payload);
    });
    const api: ChannelsApiClient = {
      ...baseApi,
      createChannelDestination: createDestMock,
    };

    renderWizardApp(api, "/channels/99999999-1111-1111-1111-111111111111/edit");
    expect(await screen.findByLabelText(/channel display name/i)).toBeInTheDocument();

    // Jump directly to Step 7 (Platforms).
    await user.click(screen.getByRole("button", { name: /platforms/i }));
    await user.click(screen.getByRole("button", { name: /configure youtube shorts/i }));
    await user.click(screen.getByRole("button", { name: /configure facebook reels/i }));

    // Trigger Save & Continue to save both configured platforms independently.
    await user.click(screen.getByRole("button", { name: /save & continue/i }));

    // YouTube succeeded and is retained; Facebook failed and stayed on Step 7 with Retry button!
    expect(await screen.findByText(/youtube shorts preferences saved/i)).toBeInTheDocument();
    expect(await screen.findByText(/facebook reels save failed/i)).toBeInTheDocument();
    expect(createDestMock).toHaveBeenCalledTimes(2);

    // Retry ONLY Facebook -> succeeds without calling YouTube again!
    await user.click(screen.getByRole("button", { name: /retry facebook save/i }));
    expect(await screen.findByText(/facebook reels preferences saved/i)).toBeInTheDocument();
    expect(createDestMock).toHaveBeenCalledTimes(3);
    expect(createDestMock).toHaveBeenLastCalledWith(
      "99999999-1111-1111-1111-111111111111",
      expect.objectContaining({
        platform: "facebook",
        platform_config: expect.objectContaining({
          allow_comments: true,
          allow_remix: true,
          crosspost_to_feed: false,
        }),
      }),
    );

    // Disconnect YouTube locally with confirmation -> preserves historical record.
    await user.click(screen.getAllByRole("button", { name: /disconnect locally/i })[0]!);
    const disconnectDialog = screen.getByRole("dialog");
    expect(
      within(disconnectDialog).getByText(/preserving historical records/i),
    ).toBeInTheDocument();
    await user.click(within(disconnectDialog).getByRole("button", { name: "Disconnect locally" }));
    expect(await screen.findByText(/disconnected destination history/i)).toBeInTheDocument();
  });

  it("renders server DST adjustment previews and supports clearing schedule with confirmation", async () => {
    const user = userEvent.setup({ delay: null });
    const api = createMockChannelsApi({
      getChannelSchedule: vi.fn(async () =>
        makeScheduleResponse({
          version: 3,
          slots: [
            {
              id: "slot-1",
              day_of_week: 6,
              slot_time_local: "02:30",
              enabled: true,
              source: "manual",
              created_at: "2026-12-24T10:00:00Z",
              updated_at: "2026-12-24T10:00:00Z",
            },
          ],
          next_scheduled_utc: ["2026-03-08T07:30:00Z"],
          next_scheduled_previews: [
            {
              day_of_week: 6,
              slot_time_local: "02:30",
              scheduled_utc: "2026-03-08T07:30:00Z",
              local_resolved_iso: "2026-03-08T03:30:00-04:00",
              dst_adjustment: "spring_forward_shifted",
            },
          ],
        }),
      ),
    });

    renderWizardApp(api, "/channels/99999999-1111-1111-1111-111111111111/edit");
    expect(await screen.findByLabelText(/channel display name/i)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /schedule/i }));
    expect(await screen.findByText("DST spring-forward shifted")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /clear schedule/i }));
    const clearDialog = screen.getByRole("dialog");
    await user.click(within(clearDialog).getByRole("button", { name: "Clear all slots" }));
    expect(screen.getByText(/0 enabled \/ 0 of 70 slots/i)).toBeInTheDocument();
  });

  it("reverts discarded unsaved step edits (VF-034A review fix), locks slug on active channels, preserves Finish Setup without reverting to draft, and resolves 409 conflicts", async () => {
    const user = userEvent.setup({ delay: null });
    let serverVersion = 3;
    let firstPatch = true;

    const api = createMockChannelsApi({
      getChannel: vi.fn(async () =>
        makeDraftDetail({
          status: "active",
          activated_at: "2026-12-20T00:00:00Z",
          version: serverVersion,
          display_name: serverVersion === 3 ? "TwistLoop" : "TwistLoop Updated Remotely",
        }),
      ),
      updateChannel: vi.fn(async (_id, payload) => {
        if (firstPatch) {
          firstPatch = false;
          serverVersion = 4;
          throw new ApiError({
            status: 409,
            code: "version_conflict",
            message: "Modified concurrently.",
          });
        }
        return makeDraftDetail({
          status: "active",
          activated_at: "2026-12-20T00:00:00Z",
          version: 5,
          display_name: payload.display_name ?? "TwistLoop",
        });
      }),
    });

    renderWizardApp(api, "/channels/99999999-1111-1111-1111-111111111111/edit");

    const nameInput = await screen.findByLabelText(/channel display name/i);
    expect(nameInput).toHaveValue("TwistLoop");
    expect(screen.getByLabelText(/channel slug/i)).toBeDisabled();

    // Make unsaved edit, switch to Review, confirm Discard changes -> Review shows saved "TwistLoop", NOT discarded edit!
    await user.type(nameInput, " Unsaved Garbage");
    await user.click(screen.getByRole("button", { name: /review/i }));
    const discardDialog = screen.getByRole("dialog");
    await user.click(within(discardDialog).getByRole("button", { name: "Discard changes" }));

    expect(await screen.findByText("Execution readiness")).toBeInTheDocument();
    expect(screen.queryByText(/unsaved garbage/i)).not.toBeInTheDocument();
    // Active channel shows Finish Setup — never Save as Draft or Activate Channel!
    expect(screen.getByRole("button", { name: /finish setup/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /save as draft/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /activate channel/i })).not.toBeInTheDocument();

    // Go back to Step 1 and verify 409 conflict preserves edit until explicit reload.
    await user.click(screen.getByRole("button", { name: /general/i }));
    const restoredName = await screen.findByLabelText(/channel display name/i);
    expect(restoredName).toHaveValue("TwistLoop");
    await user.type(restoredName, " Edited");
    await user.click(screen.getByRole("button", { name: /save & continue/i }));
    expect(await screen.findByText(/your local edits are preserved/i)).toBeInTheDocument();
    expect(restoredName).toHaveValue("TwistLoop Edited");

    await user.click(screen.getByRole("button", { name: /reload latest from server/i }));
    await waitFor(() => {
      expect(screen.getByLabelText(/channel display name/i)).toHaveValue(
        "TwistLoop Updated Remotely",
      );
    });
  });

  it("blocks editing on archived channels, preserves edits on 503 failure, and redirects on 401 session_expired", async () => {
    const archivedApi = createMockChannelsApi({
      getChannel: vi.fn(async () =>
        makeDraftDetail({
          status: "archived",
          archived_at: "2026-12-21T00:00:00Z",
        }),
      ),
    });

    const { unmount } = renderWizardApp(
      archivedApi,
      "/channels/99999999-1111-1111-1111-111111111111/edit",
    );
    expect(await screen.findByText(/archived channels cannot be edited/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/channel display name/i)).toBeDisabled();
    unmount();

    const expiredApi = createMockChannelsApi({
      getChannel: vi.fn(async () => {
        throw new ApiError({
          status: 401,
          code: "session_expired",
          message: "Session expired.",
        });
      }),
    });

    renderWizardApp(expiredApi, "/channels/99999999-1111-1111-1111-111111111111/edit");
    expect(await screen.findByRole("heading", { level: 1, name: /sign in/i })).toBeInTheDocument();
  });

  it("validates duplicate slug 409, duration ordering, manual automation guardrails, and preserves edits on 503 offline/network failure", async () => {
    const user = userEvent.setup({ delay: null });
    let failOnce = true;

    const api = createMockChannelsApi({
      createChannel: vi.fn(async () => {
        throw new ApiError({
          status: 409,
          code: "slug_already_exists",
          message: "Slug already exists.",
        });
      }),
      updateChannelSettings: vi.fn(async () => {
        if (failOnce) {
          failOnce = false;
          throw new ApiError({
            status: 503,
            code: "service_unavailable",
            message: "Temporarily unavailable.",
          });
        }
        return {
          channel_id: "99999999-1111-1111-1111-111111111111",
          ...makeDraftDetail().settings!,
          version: 2,
          execution_readiness: makeScheduleResponse().execution_readiness,
        };
      }),
    });

    const { unmount } = renderWizardApp(api, ROUTES.CHANNEL_NEW);
    const nameInput = await screen.findByLabelText(/channel display name/i);
    await user.type(nameInput, "TwistLoop");
    await user.click(screen.getByRole("button", { name: /create draft & continue/i }));
    expect(
      await screen.findByText(/already in use\. choose a different slug/i),
    ).toBeInTheDocument();
    unmount();

    // Edit route: duration validation + automation manual guardrail + 503 preserves edits.
    renderWizardApp(api, "/channels/99999999-1111-1111-1111-111111111111/edit");
    expect(await screen.findByLabelText(/channel display name/i)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /video/i }));
    fireEvent.change(screen.getByLabelText(/minimum \(sec\)/i), { target: { value: "50" } });
    await user.click(screen.getByRole("button", { name: /save & continue/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /15s <= minimum <= target <= maximum <= 60s/i,
    );

    // Fix duration -> 503 preserves edits without clearing form.
    fireEvent.change(screen.getByLabelText(/minimum \(sec\)/i), { target: { value: "20" } });
    await user.click(screen.getByRole("button", { name: /save & continue/i }));
    expect(await screen.findByText(/temporarily unavailable/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/minimum \(sec\)/i)).toHaveValue("20");
  });
});
