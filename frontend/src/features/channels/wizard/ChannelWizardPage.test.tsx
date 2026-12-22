import { QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
import { ApiError } from "@/services/apiError";
import type { AuthApiClient } from "@/services/authApi";
import type { ChannelsApiClient } from "@/services/channelsApi";
import type {
  ChannelDetail,
  ChannelScheduleResponse,
  ChannelSettingsResponse,
  NicheCatalogResponse,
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
      timezone: "UTC",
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
        hook_style: "bold_question",
        cta_template: "Guess the twist in comments.",
        require_originality_check: true,
        ai_disclosure_required: false,
        content_safety_level: "standard",
      },
      media_preferences: {
        schema_version: 1,
        aspect_ratio: "9:16",
        tts_voice_profile: "deep_storyteller",
        tts_speaking_rate: 1.0,
        narration_style: "dramatic_storyteller",
        music_mood: "dark_suspense",
        music_volume_db: -20,
        subtitles_enabled: true,
        subtitle_style: "bold_center",
        subtitle_highlight_keywords: true,
        visual_style: "dark_cinematic",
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

const SYNTHETIC_SCHEDULE: ChannelScheduleResponse = {
  channel_id: "99999999-1111-1111-1111-111111111111",
  timezone: "UTC",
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
    blocking_reasons: ["channel_not_active"],
  },
  updated_at: "2026-12-22T10:00:00Z",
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
      execution_readiness: SYNTHETIC_SCHEDULE.execution_readiness,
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
          version: settingsVersion,
        },
      };
      return {
        channel_id: detail.id,
        ...detail.settings!,
        execution_readiness: SYNTHETIC_SCHEDULE.execution_readiness,
      };
    }),
    getChannelSchedule: vi.fn(async () => SYNTHETIC_SCHEDULE),
    getNicheCatalog: vi.fn(async () => SYNTHETIC_CATALOG),
    activateChannel: vi.fn(),
    pauseChannel: vi.fn(),
    resumeChannel: vi.fn(),
    archiveChannel: vi.fn(),
    reactivateChannel: vi.fn(),
    runLifecycleAction: vi.fn(),
    ...overrides,
  };
}

function renderWizardApp(channelsApi: ChannelsApiClient, initialPath: string = ROUTES.CHANNEL_NEW) {
  const queryClient = createAppQueryClient();
  const authApi = createTestAuthApi();

  return {
    queryClient,
    ...render(
      <ThemeProvider>
        <QueryClientProvider client={queryClient}>
          <AuthProvider api={authApi}>
            <MemoryRouter initialEntries={[initialPath]}>
              <Routes>
                <Route path={ROUTES.LOGIN} element={<LoginPage />} />
                <Route element={<AuthGuardBoundary />}>
                  <Route element={<AppShell />}>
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

describe("VF-034A Channel Creation & Editing Wizard", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
  });

  it("completes full 4-step draft creation without duplicate POST, supports custom niches/topics/conditional media, and persists zero form data to browser storage", async () => {
    const user = userEvent.setup();
    const api = createMockChannelsApi();
    renderWizardApp(api, ROUTES.CHANNEL_NEW);

    expect(
      await screen.findByRole("heading", { level: 1, name: "Create channel" }),
    ).toBeInTheDocument();

    // Only implemented steps 1-4 are shown; no broken/inactive links to future steps 5-8.
    const stepNav = screen.getByRole("navigation", { name: "Channel setup steps" });
    expect(within(stepNav).getByRole("button", { name: /general/i })).toBeInTheDocument();
    expect(within(stepNav).getByRole("button", { name: /audience/i })).toBeInTheDocument();
    expect(within(stepNav).getByRole("button", { name: /content/i })).toBeInTheDocument();
    expect(within(stepNav).getByRole("button", { name: /video style/i })).toBeInTheDocument();
    expect(within(stepNav).queryByText(/automation/i)).not.toBeInTheDocument();
    expect(within(stepNav).queryByText(/schedule/i)).not.toBeInTheDocument();

    // No POST until explicit save action.
    const nameInput = screen.getByLabelText(/channel display name/i);
    const slugInput = screen.getByLabelText(/channel slug/i);
    await user.type(nameInput, "Midnight Riddles");
    expect(slugInput).toHaveValue("midnight-riddles");

    // Manual slug edit stops automatic overwriting on subsequent display name edits.
    await user.clear(slugInput);
    await user.type(slugInput, "riddle-vault");
    await user.type(nameInput, " Studio");
    expect(slugInput).toHaveValue("riddle-vault");
    expect(api.createChannel).not.toHaveBeenCalled();

    // Create draft & advance to Audience.
    await user.click(screen.getByRole("button", { name: /create draft & continue/i }));
    await waitFor(() => {
      expect(api.createChannel).toHaveBeenCalledTimes(1);
    });
    expect(await screen.findByText("Language & target markets")).toBeInTheDocument();

    // Navigate back to General, edit display name, save -> must PATCH (never duplicate POST).
    await user.click(screen.getByRole("button", { name: "Previous" }));
    expect(await screen.findByText("Channel identity")).toBeInTheDocument();
    await user.type(screen.getByLabelText(/channel display name/i), " HQ");
    await user.click(screen.getByRole("button", { name: /save & continue/i }));
    await waitFor(() => {
      expect(api.updateChannel).toHaveBeenCalledTimes(1);
    });
    expect(api.createChannel).toHaveBeenCalledTimes(1);

    // Step 2: Audience — select additional region, filter & select timezone, choose age group.
    expect(await screen.findByText("Language & target markets")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /united kingdom/i }));
    await user.type(screen.getByLabelText(/search iana timezones/i), "New_York");
    await user.selectOptions(
      screen.getByRole("combobox", { name: /^iana timezone/i }),
      "America/New_York",
    );
    await user.click(screen.getByRole("radio", { name: /teens & adults/i }));
    await user.click(screen.getByRole("button", { name: /save & continue/i }));

    await waitFor(() => {
      expect(api.updateChannelSettings).toHaveBeenCalledWith(
        "99999999-1111-1111-1111-111111111111",
        expect.objectContaining({
          version: 1,
          timezone: "America/New_York",
          target_regions: expect.arrayContaining(["US", "GB"]),
          content_preferences: expect.objectContaining({
            audience_age_group: "teens_and_adults",
          }),
        }),
      );
    });

    // Step 3: Content — add custom niche, add & remove another, verify topic overlap check.
    expect(await screen.findByText("Content niches")).toBeInTheDocument();
    await user.type(screen.getByLabelText(/custom niche label/i), "Deep Sea Mysteries");
    await user.click(screen.getByRole("button", { name: "Add custom niche" }));
    expect(screen.getByText("deep_sea_mysteries")).toBeInTheDocument();

    // Add a temporary custom niche and remove it cleanly (removes dangling category).
    await user.type(screen.getByLabelText(/custom niche label/i), "Temp Niche");
    await user.click(screen.getByRole("button", { name: "Add custom niche" }));
    await user.click(screen.getByRole("button", { name: "Remove custom niche Temp Niche" }));
    expect(screen.queryByText("temp_niche")).not.toBeInTheDocument();

    // Focus vs excluded topic overlap rejection.
    await user.type(screen.getByLabelText(/topic preferences/i), "maritime lore");
    await user.click(screen.getByRole("button", { name: "Add focus topic" }));
    await user.type(screen.getByLabelText(/excluded topics/i), "maritime lore");
    await user.click(screen.getByRole("button", { name: "Add excluded topic" }));
    expect(screen.getByText(/already in focus topics/i)).toBeInTheDocument();

    await user.clear(screen.getByLabelText(/excluded topics/i));
    await user.type(screen.getByLabelText(/excluded topics/i), "politics");
    await user.click(screen.getByRole("button", { name: "Add excluded topic" }));

    await user.click(screen.getByRole("button", { name: /save & continue/i }));
    await waitFor(() => {
      expect(api.updateChannelSettings).toHaveBeenLastCalledWith(
        "99999999-1111-1111-1111-111111111111",
        expect.objectContaining({
          version: 2,
          categories: expect.arrayContaining(["comedy_memes", "deep_sea_mysteries"]),
          custom_niches: [{ slug: "deep_sea_mysteries", label: "Deep Sea Mysteries" }],
        }),
      );
    });

    // Step 4: Video Style — conditional music volume hides when mood is "none"; duration validation blocks invalid bounds.
    expect(await screen.findByText("Duration & framing")).toBeInTheDocument();
    expect(screen.getByLabelText(/music mix volume/i)).toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText(/music mood/i), "none");
    expect(screen.queryByLabelText(/music mix volume/i)).not.toBeInTheDocument();

    // Invalid duration ordering (min > target).
    fireEvent.change(screen.getByLabelText(/minimum \(sec\)/i), { target: { value: "50" } });
    await user.click(screen.getByRole("button", { name: /save & finish/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /15s <= minimum <= target <= maximum <= 60s/i,
    );

    // Fix duration ordering & finish -> navigates to channel detail without auto-activating.
    fireEvent.change(screen.getByLabelText(/minimum \(sec\)/i), { target: { value: "20" } });
    await user.click(screen.getByRole("button", { name: /save & finish/i }));

    expect(
      await screen.findByRole("heading", { level: 1, name: "Midnight Riddles Studio HQ" }),
    ).toBeInTheDocument();
    expect(api.activateChannel).not.toHaveBeenCalled();
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("displays inline duplicate slug conflict error (409 slug_already_exists) without clearing edits", async () => {
    const user = userEvent.setup();
    const api = createMockChannelsApi({
      createChannel: vi.fn(async () => {
        throw new ApiError({
          status: 409,
          code: "slug_already_exists",
          message: "Slug already exists.",
        });
      }),
    });

    renderWizardApp(api, ROUTES.CHANNEL_NEW);
    const nameInput = await screen.findByLabelText(/channel display name/i);
    await user.type(nameInput, "TwistLoop");
    await user.click(screen.getByRole("button", { name: /create draft & continue/i }));

    expect(
      await screen.findByText(/already in use\. choose a different slug/i),
    ).toBeInTheDocument();
    expect(nameInput).toHaveValue("TwistLoop");
  });

  it("hydrates existing active channel with locked slug, guards unsaved changes, and resolves 409 version conflicts with reload", async () => {
    const user = userEvent.setup();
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

    // Slug is locked after activation.
    const slugInput = screen.getByLabelText(/channel slug/i);
    expect(slugInput).toBeDisabled();
    expect(screen.getByText(/locked after activation/i)).toBeInTheDocument();

    // Unsaved changes guard prompts before switching steps.
    await user.type(nameInput, " Edited");
    await user.click(screen.getByRole("button", { name: /audience/i }));
    const discardDialog = screen.getByRole("dialog");
    expect(within(discardDialog).getByText(/discard unsaved changes/i)).toBeInTheDocument();
    await user.click(within(discardDialog).getByRole("button", { name: "Cancel" }));
    expect(nameInput).toHaveValue("TwistLoop Edited");

    // 409 version conflict preserves local edit and displays reload button.
    await user.click(screen.getByRole("button", { name: /save & continue/i }));
    expect(await screen.findByText(/your local edits are preserved/i)).toBeInTheDocument();
    expect(nameInput).toHaveValue("TwistLoop Edited");

    // Clicking Reload latest from server fetches version 4 cleanly.
    await user.click(screen.getByRole("button", { name: /reload latest from server/i }));
    await waitFor(() => {
      expect(screen.getByLabelText(/channel display name/i)).toHaveValue(
        "TwistLoop Updated Remotely",
      );
    });
  });

  it("blocks editing on archived channels and redirects to login on 401 session_expired", async () => {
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
    expect(screen.queryByRole("button", { name: /save & continue/i })).not.toBeInTheDocument();
    unmount();

    // 401 session expiry redirects cleanly to LoginPage.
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

  it("preserves local edits on 503 partial save failure and supports Save & Exit", async () => {
    const user = userEvent.setup();
    let failOnce = true;

    const api = createMockChannelsApi({
      updateChannel: vi.fn(async (_id, payload) => {
        if (failOnce) {
          failOnce = false;
          throw new ApiError({
            status: 503,
            code: "service_unavailable",
            message: "Temporarily unavailable.",
          });
        }
        return makeDraftDetail({
          display_name: payload.display_name ?? "Midnight Riddles",
          version: 2,
        });
      }),
    });

    renderWizardApp(api, "/channels/99999999-1111-1111-1111-111111111111/edit");

    const nameInput = await screen.findByLabelText(/channel display name/i);
    await user.clear(nameInput);
    await user.type(nameInput, "Midnight Riddles Draft");

    await user.click(screen.getByRole("button", { name: /save & exit/i }));
    expect(await screen.findByText(/temporarily unavailable/i)).toBeInTheDocument();
    expect(nameInput).toHaveValue("Midnight Riddles Draft");

    await user.click(screen.getByRole("button", { name: /save & exit/i }));
    expect(
      await screen.findByRole("heading", { level: 1, name: "Midnight Riddles Draft" }),
    ).toBeInTheDocument();
  });
});
