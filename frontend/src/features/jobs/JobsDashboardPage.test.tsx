import { QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createAppQueryClient, JOBS_QUERY_KEYS } from "@/app/queryClient";
import { MOBILE_PRIMARY_NAV_ITEMS, MOBILE_SECONDARY_NAV_ITEMS, ROUTES } from "@/app/routes";
import { ThemeProvider } from "@/app/ThemeProvider";
import { MobileBottomNavigation } from "@/components/layout/MobileBottomNavigation";
import { AuthGuardBoundary } from "@/features/auth/AuthGuardBoundary";
import { AuthProvider } from "@/features/auth/AuthProvider";
import { ActiveChannelProvider } from "@/features/channels/ActiveChannelProvider";
import { OverviewPage } from "@/features/dashboard/OverviewPage";
import { JobDetailPage } from "@/features/jobs/JobDetailPage";
import {
  countPollingEligibleJobs,
  evaluateJobRetryEligibility,
  formatJobTimestampCompact,
  formatJobTimestampLocal,
  formatJobTypeLabel,
  resolveMockCapabilityState,
} from "@/features/jobs/jobFormatters";
import { JobsDashboardPage } from "@/features/jobs/JobsDashboardPage";
import { PwaProvider } from "@/features/pwa/PwaProvider";
import { ApiError } from "@/services/apiError";
import type { AuthApiClient } from "@/services/authApi";
import type { ChannelsApiClient } from "@/services/channelsApi";
import type { HealthApiClient } from "@/services/healthApi";
import type { JobsApiClient } from "@/services/jobsApi";
import type { AdminProfile, CurrentSession } from "@/types/auth";
import type { ChannelListItem, ChannelListResponse } from "@/types/channels";
import type {
  JobDetail,
  JobsOverviewSummaryResponse,
  JobStatusCounts,
  JobSummary,
} from "@/types/jobs";

const ADMIN: AdminProfile = {
  id: "00000000-0000-0000-0000-000000000001",
  email: "admin@example.invalid",
  is_active: true,
  mfa_enabled: true,
  remaining_recovery_codes: 9,
  last_login_at: "2026-12-31T08:00:00Z",
};

const SESSION: CurrentSession = {
  id: "00000000-0000-0000-0000-000000000010",
  device_label: "Chrome on Windows",
  ip_prefix: "203.0.113.0/24",
  created_at: "2026-12-31T08:00:00Z",
  last_activity_at: "2026-12-31T08:01:00Z",
  idle_expires_at: "2026-12-31T08:31:00Z",
  absolute_expires_at: "2027-01-01T08:00:00Z",
};

const CHANNEL_1: ChannelListItem = {
  id: "22222222-2222-4222-8222-222222222222",
  slug: "twistloop",
  display_name: "TwistLoop",
  description: null,
  status: "active",
  language: "en",
  timezone: "Asia/Colombo",
  target_regions: ["US"],
  categories: ["comedy_memes"],
  automation_mode: "manual",
  auto_publish: false,
  daily_target: 2,
  destination_summary: { total: 2, active: 0, pending: 2, platforms: ["youtube", "facebook"] },
  activated_at: "2026-12-30T00:00:00Z",
  paused_at: null,
  archived_at: null,
  created_at: "2026-12-30T00:00:00Z",
  updated_at: "2026-12-30T00:00:00Z",
  version: 1,
};

function makeCounts(overrides: Partial<JobStatusCounts> = {}): JobStatusCounts {
  return {
    queued: 0,
    running: 0,
    retry_scheduled: 0,
    cancel_requested: 0,
    completed: 0,
    failed: 0,
    cancelled: 0,
    ...overrides,
  };
}

function makeJob(overrides: Partial<JobSummary> = {}): JobSummary {
  return {
    id: "11111111-1111-4111-8111-111111111111",
    channel_id: CHANNEL_1.id,
    channel_slug: CHANNEL_1.slug,
    channel_display_name: CHANNEL_1.display_name,
    job_type: "mock_pipeline_simulation",
    is_simulated: true,
    status: "running",
    priority: 50,
    idempotency_key: "mock-key-1",
    retried_from_job_id: null,
    progress_percent: 60,
    progress_message: "Simulated step 3 of 5",
    attempt_count: 1,
    max_attempts: 3,
    timeout_seconds: 60,
    scheduled_for: "2026-12-31T08:00:00Z",
    expires_at: null,
    execution_deadline_at: "2026-12-31T08:01:00Z",
    last_heartbeat_at: "2026-12-31T08:00:30Z",
    last_error_code: null,
    last_error_message: null,
    cancel_requested_at: null,
    cancel_reason: null,
    started_at: "2026-12-31T08:00:02Z",
    completed_at: null,
    created_at: "2026-12-31T08:00:00Z",
    updated_at: "2026-12-31T08:00:30Z",
    version: 2,
    ...overrides,
  };
}

function makeSummary(
  overrides: Partial<JobsOverviewSummaryResponse> = {},
): JobsOverviewSummaryResponse {
  const counts = overrides.counts_by_status ?? makeCounts();
  return {
    scope: { channel_id: null },
    counts_by_status: counts,
    active_jobs_count:
      counts.queued + counts.running + counts.retry_scheduled + counts.cancel_requested,
    capacity: {
      queued_global: counts.queued + counts.retry_scheduled,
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
    mock_jobs_enabled: true,
    observed_at: "2026-12-31T08:01:00Z",
    ...overrides,
  };
}

function makeAuthApi(): AuthApiClient {
  return {
    getCsrf: vi.fn(async () => ({ csrf_token: "synthetic-csrf" })),
    getMe: vi.fn(async () => ADMIN),
    getCurrentSession: vi.fn(async () => SESSION),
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

function makeChannelsApi(items: readonly ChannelListItem[] = [CHANNEL_1]): ChannelsApiClient {
  const listResp: ChannelListResponse = {
    items: [...items],
    pagination: { total: items.length, limit: 50, offset: 0 },
    counts_by_status: {
      draft: 0,
      active: items.filter((c) => c.status === "active").length,
      paused: 0,
      archived: items.filter((c) => c.status === "archived").length,
    },
  };
  return {
    listChannels: vi.fn(async () => listResp),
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

function makeHealthApi(): HealthApiClient {
  return {
    getHealth: vi.fn(async () => ({
      status: "healthy",
      service: "viralflow-api",
      version: "0.1.0",
    })),
    getReadiness: vi.fn(async () => ({ status: "ready" as const, database: "connected" as const })),
    getSystemHealthSnapshot: vi.fn(async () => ({
      overallStatus: "healthy" as const,
      apiStatus: "healthy" as const,
      databaseStatus: "healthy" as const,
      serviceName: "viralflow-api",
      serviceVersion: "0.1.0",
      databaseDetail: "connected" as const,
      checkedAt: "2026-12-31T08:01:00Z",
      isHealthyCheck: true,
      errorMessage: null,
    })),
  };
}

function setOnline(online: boolean) {
  Object.defineProperty(navigator, "onLine", { configurable: true, value: online });
  window.dispatchEvent(new Event(online ? "online" : "offline"));
}

function setVisibility(state: DocumentVisibilityState) {
  Object.defineProperty(document, "visibilityState", { configurable: true, value: state });
  document.dispatchEvent(new Event("visibilitychange"));
}

function renderInProviders(
  ui: ReactNode,
  {
    initialEntry = ROUTES.JOBS,
    routePath = "*",
    authApi = makeAuthApi(),
    channelsApi = makeChannelsApi(),
    queryClient = createAppQueryClient(),
  }: {
    initialEntry?: string;
    routePath?: string;
    authApi?: AuthApiClient;
    channelsApi?: ChannelsApiClient;
    queryClient?: ReturnType<typeof createAppQueryClient>;
  } = {},
) {
  const utils = render(
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <PwaProvider>
          <AuthProvider api={authApi} pollIntervalMs={600_000}>
            <MemoryRouter initialEntries={[initialEntry]}>
              <Routes>
                <Route element={<AuthGuardBoundary />}>
                  <Route
                    path={routePath}
                    element={<ActiveChannelProvider api={channelsApi}>{ui}</ActiveChannelProvider>}
                  />
                </Route>
              </Routes>
            </MemoryRouter>
          </AuthProvider>
        </PwaProvider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return { ...utils, queryClient, authApi, channelsApi };
}

describe("VF-044 Jobs Dashboard, Detail, Polling & Navigation", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    setOnline(true);
    setVisibility("visible");
  });

  afterEach(() => {
    vi.useRealTimers();
    setOnline(true);
    setVisibility("visible");
  });

  it("enforces Issue #49 polling eligibility excluding retry_scheduled", () => {
    expect(
      countPollingEligibleJobs(makeCounts({ retry_scheduled: 4, completed: 2, failed: 1 })),
    ).toBe(0);
    expect(countPollingEligibleJobs(makeCounts({ queued: 1 }))).toBe(1);
    expect(countPollingEligibleJobs(makeCounts({ running: 2 }))).toBe(2);
    expect(countPollingEligibleJobs(makeCounts({ cancel_requested: 1 }))).toBe(1);
  });

  it("renders 4 primary mobile navigation items (Overview, Channels, Jobs, More) with Sessions & Settings in More sheet", async () => {
    const user = userEvent.setup();
    expect(MOBILE_PRIMARY_NAV_ITEMS.map((i) => i.label)).toEqual(["Overview", "Channels", "Jobs"]);
    expect(MOBILE_SECONDARY_NAV_ITEMS.map((i) => i.label)).toEqual(["Sessions", "Settings"]);

    render(
      <ThemeProvider>
        <MemoryRouter initialEntries={[ROUTES.JOBS]}>
          <MobileBottomNavigation />
        </MemoryRouter>
      </ThemeProvider>,
    );

    const mobileNav = screen.getByRole("navigation", { name: "Mobile navigation" });
    expect(within(mobileNav).getByRole("link", { name: "Overview" })).toBeInTheDocument();
    expect(within(mobileNav).getByRole("link", { name: "Channels" })).toBeInTheDocument();
    expect(within(mobileNav).getByRole("link", { name: "Jobs" })).toBeInTheDocument();
    const moreBtn = within(mobileNav).getByRole("button", { name: "More navigation options" });
    expect(moreBtn).toBeInTheDocument();

    await user.click(moreBtn);
    const dialog = screen.getByRole("dialog", { name: "More" });
    expect(within(dialog).getByRole("link", { name: "Sessions" })).toBeInTheDocument();
    expect(within(dialog).getByRole("link", { name: "Settings" })).toBeInTheDocument();

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "More" })).not.toBeInTheDocument();
    expect(moreBtn).toHaveFocus();
  });

  it("renders empty queue, worker offline/capability warnings, progress bar, cancel_requested distinction, and zero private storage writes", async () => {
    const runningJob = makeJob({ status: "running", progress_percent: 65 });
    const failedJob = makeJob({
      id: "55555555-5555-4555-8555-555555555555",
      status: "failed",
      progress_percent: 25,
      last_error_code: "simulated_permanent",
      last_error_message: "Permanent failure",
      version: 3,
    });
    const counts = makeCounts({
      queued: 1,
      running: 1,
      retry_scheduled: 1,
      cancel_requested: 1,
      completed: 2,
      failed: 1,
      cancelled: 0,
    });

    const jobsApi: JobsApiClient = {
      listJobs: vi.fn(async () => ({
        items: [runningJob, failedJob],
        pagination: { total: 2, limit: 20, offset: 0 },
        counts_by_status: counts,
      })),
      getJobsSummary: vi.fn(async () =>
        makeSummary({
          counts_by_status: counts,
          unclaimable_queued_count: 1,
          workers: {
            online_count: 1,
            busy_count: 1,
            idle_count: 0,
            draining_count: 0,
            offline_count: 1,
            stale_count: 1,
            stale_threshold_seconds: 90,
            items: [
              {
                worker_name: "viralflow-worker-1",
                status: "busy",
                is_online: true,
                is_stale: false,
                concurrency_limit: 1,
                supported_job_types: ["mock_noop"],
                current_job_id: runningJob.id,
                started_at: "2026-12-31T07:50:00Z",
                last_heartbeat_at: "2026-12-31T08:00:45Z",
              },
            ],
          },
        }),
      ),
      getJobDetail: vi.fn(),
      enqueueMockJob: vi.fn(),
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };

    renderInProviders(<JobsDashboardPage jobsApi={jobsApi} pollIntervalMs={15_000} />);

    expect(await screen.findByRole("heading", { level: 1, name: "Jobs" })).toBeInTheDocument();
    const workersBtn = await screen.findByRole("button", { name: /Workers \(1\)/i });
    await userEvent.setup().click(workersBtn);
    expect(screen.getByText("viralflow-worker-1")).toBeInTheDocument();
    expect(
      screen.getByText(/waiting for an active channel or a compatible worker/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "View cancellation requests" })).toBeInTheDocument();
    expect(screen.queryByText(/View cancel_requested/i)).not.toBeInTheDocument();
    expect(screen.getAllByRole("progressbar")[0]).toHaveAttribute("aria-valuenow", "65");
    expect(screen.getAllByText("Simulated").length).toBeGreaterThan(0);

    // Zero private job data persisted to browser storage.
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("polls every 15s with X-ViralFlow-Background-Poll: 1 ONLY while queued/running/cancel_requested exist and stops completely when idle or retry_scheduled-only", async () => {
    vi.useFakeTimers();
    const listJobsMock = vi.fn<JobsApiClient["listJobs"]>(async () => ({
      items: [makeJob({ status: "running" })],
      pagination: { total: 1, limit: 20, offset: 0 },
      counts_by_status: makeCounts({ running: 1 }),
    }));
    const summaryMock = vi.fn<JobsApiClient["getJobsSummary"]>(async () =>
      makeSummary({ counts_by_status: makeCounts({ running: 1 }) }),
    );
    const jobsApi: JobsApiClient = {
      listJobs: listJobsMock,
      getJobsSummary: summaryMock,
      getJobDetail: vi.fn(),
      enqueueMockJob: vi.fn(),
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };

    const { unmount } = renderInProviders(
      <JobsDashboardPage jobsApi={jobsApi} pollIntervalMs={15_000} />,
    );

    // Let initial interactive load settle.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(summaryMock).toHaveBeenCalledTimes(1);
    expect(listJobsMock).toHaveBeenCalledTimes(1);

    // Advance 15s while active job exists -> background poll fires with backgroundPoll: true!
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(summaryMock).toHaveBeenCalledTimes(2);
    expect(summaryMock.mock.calls[1]?.[1]).toMatchObject({ backgroundPoll: true });
    expect(listJobsMock.mock.calls[1]?.[1]).toMatchObject({ backgroundPoll: true });

    // Hide document -> polling pauses cleanly!
    await act(async () => {
      setVisibility("hidden");
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(summaryMock).toHaveBeenCalledTimes(2);

    // Return visible, now queue has ONLY retry_scheduled (0 eligible active jobs!) -> polling STOPS!
    summaryMock.mockResolvedValue(
      makeSummary({ counts_by_status: makeCounts({ retry_scheduled: 2 }) }),
    );
    listJobsMock.mockResolvedValue({
      items: [makeJob({ status: "retry_scheduled" })],
      pagination: { total: 1, limit: 20, offset: 0 },
      counts_by_status: makeCounts({ retry_scheduled: 2 }),
    });

    await act(async () => {
      setVisibility("visible");
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(summaryMock).toHaveBeenCalledTimes(3);

    // Advance 60 seconds with only retry_scheduled -> ZERO additional automatic polls!
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(summaryMock).toHaveBeenCalledTimes(3);

    unmount();
  });

  it("handles confirmed Cancel & Retry dialogs including 409 version_conflict and active_retry_already_exists", async () => {
    const user = userEvent.setup();
    const failedJob = makeJob({
      id: "66666666-6666-4666-8666-666666666666",
      status: "failed",
      version: 3,
      last_error_code: "simulated_fail",
      last_error_message: "Simulated failure",
    });
    const detailResp: JobDetail = {
      ...failedJob,
      input_payload: { scenario: "permanent_fail" },
      result_payload: null,
      latest_retry_job_id: null,
      attempts: [
        {
          id: "77777777-7777-4777-8777-777777777777",
          attempt_number: 1,
          worker_name: "vf-worker-local",
          status: "permanent_failed",
          started_at: "2026-12-31T08:00:02Z",
          finished_at: "2026-12-31T08:00:05Z",
          duration_ms: 3000,
          error_code: "simulated_fail",
          error_message: "Simulated failure",
          retryable: false,
          result_summary: null,
          created_at: "2026-12-31T08:00:02Z",
        },
      ],
    };

    const retryMock = vi.fn().mockRejectedValueOnce(
      new ApiError({
        status: 409,
        code: "active_retry_already_exists",
        message: "An active retry job already exists.",
        existingRetryJobId: "88888888-8888-4888-8888-888888888888",
      }),
    );

    const jobsApi: JobsApiClient = {
      listJobs: vi.fn(),
      getJobsSummary: vi.fn(async () => makeSummary({ mock_jobs_enabled: true })),
      getJobDetail: vi.fn(async () => detailResp),
      enqueueMockJob: vi.fn(),
      cancelJob: vi.fn(),
      retryJob: retryMock,
    };

    renderInProviders(<JobDetailPage jobsApi={jobsApi} pollIntervalMs={15_000} />, {
      initialEntry: `/jobs/${failedJob.id}`,
      routePath: ROUTES.JOB_DETAIL,
    });

    expect(await screen.findByText("Attempt #1")).toBeInTheDocument();
    expect(screen.getByText("vf-worker-local")).toBeInTheDocument();

    // Expand pure-text JSON viewer.
    await user.click(screen.getByRole("button", { name: /Input Payload/i }));
    expect(screen.getByText(/"scenario": "permanent_fail"/)).toBeInTheDocument();

    // Open Retry confirmation dialog and trigger 409 active_retry_already_exists.
    await user.click(screen.getByRole("button", { name: "Retry Job" }));
    const dialog = screen.getByRole("dialog", { name: "Retry background job?" });
    await user.click(within(dialog).getByRole("button", { name: "Create Retry Job" }));

    expect(await within(dialog).findByText(/Active retry already exists/i)).toBeInTheDocument();
    expect(within(dialog).getByRole("link", { name: /Open active retry job/i })).toHaveAttribute(
      "href",
      "/jobs/88888888-8888-4888-8888-888888888888",
    );
  });

  it("clears private JOBS_QUERY_KEYS cache when 401 session_expired occurs", async () => {
    const authApi = makeAuthApi();
    const jobsApi: JobsApiClient = {
      listJobs: vi
        .fn()
        .mockRejectedValue(
          new ApiError({ status: 401, code: "session_expired", message: "Session expired." }),
        ),
      getJobsSummary: vi.fn(async () => makeSummary()),
      getJobDetail: vi.fn(),
      enqueueMockJob: vi.fn(),
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };

    const queryClient = createAppQueryClient();
    queryClient.setQueryData(JOBS_QUERY_KEYS.summary(null), makeSummary());

    renderInProviders(<JobsDashboardPage jobsApi={jobsApi} pollIntervalMs={15_000} />, {
      authApi,
      queryClient,
    });

    await waitFor(() => {
      expect(queryClient.getQueryData(JOBS_QUERY_KEYS.summary(null))).toBeUndefined();
    });
  });

  it("integrates Background Queue & Workers card on OverviewPage without idle polling", async () => {
    const jobsApi: JobsApiClient = {
      listJobs: vi.fn(),
      getJobsSummary: vi.fn(async () =>
        makeSummary({
          counts_by_status: makeCounts({ queued: 3, running: 1, failed: 2 }),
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
                status: "busy",
                is_online: true,
                is_stale: false,
                concurrency_limit: 1,
                supported_job_types: ["mock_noop"],
                current_job_id: null,
                started_at: "2026-12-31T08:00:00Z",
                last_heartbeat_at: "2026-12-31T08:00:50Z",
              },
            ],
          },
        }),
      ),
      getJobDetail: vi.fn(),
      enqueueMockJob: vi.fn(),
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };

    renderInProviders(
      <OverviewPage
        healthApi={makeHealthApi()}
        channelsApi={makeChannelsApi()}
        jobsApi={jobsApi}
        pollIntervalMs={600_000}
      />,
      { initialEntry: ROUTES.OVERVIEW },
    );

    const card = await screen.findByLabelText("Background queue and worker status");
    expect(await within(card).findByText("1 Online · 1 Busy")).toBeInTheDocument();
    expect(within(card).getByRole("link", { name: /Open Jobs/i })).toHaveAttribute(
      "href",
      ROUTES.JOBS,
    );
    expect(jobsApi.getJobsSummary).toHaveBeenCalledWith(
      null,
      expect.objectContaining({ backgroundPoll: true }),
    );
  });

  it("handles Cancel 409 version_conflict by refreshing authoritative data and supports filtering/pagination", async () => {
    const user = userEvent.setup();
    let currentVersion = 1;
    const queuedJob = () =>
      makeJob({
        id: "99999999-9999-4999-8999-999999999999",
        status: "queued",
        progress_percent: 0,
        version: currentVersion,
      });

    const listJobsMock = vi.fn<JobsApiClient["listJobs"]>(async () => ({
      items: [queuedJob()],
      pagination: { total: 25, limit: 20, offset: 0 },
      counts_by_status: makeCounts({ queued: 25 }),
    }));
    const cancelMock = vi
      .fn<JobsApiClient["cancelJob"]>()
      .mockRejectedValueOnce(
        new ApiError({
          status: 409,
          code: "version_conflict",
          message: "Job modified concurrently.",
        }),
      )
      .mockResolvedValueOnce({ ...queuedJob(), status: "cancelled", version: 3 });

    const jobsApi: JobsApiClient = {
      listJobs: listJobsMock,
      getJobsSummary: vi.fn(async () =>
        makeSummary({ counts_by_status: makeCounts({ queued: 25 }) }),
      ),
      getJobDetail: vi.fn(),
      enqueueMockJob: vi.fn(),
      cancelJob: cancelMock,
      retryJob: vi.fn(),
    };

    renderInProviders(<JobsDashboardPage jobsApi={jobsApi} pollIntervalMs={600_000} />);

    const cancelButtons = await screen.findAllByRole("button", { name: /^Cancel$/i });
    await user.click(cancelButtons[0]!);
    const dialog = screen.getByRole("dialog", { name: "Cancel background job?" });

    currentVersion = 2;
    await user.click(within(dialog).getByRole("button", { name: "Cancel Job" }));
    expect(await within(dialog).findByText(/Job updated concurrently/i)).toBeInTheDocument();

    // Confirm again with refreshed version=2 -> succeeds!
    await user.click(within(dialog).getByRole("button", { name: "Cancel Job" }));
    await waitFor(() => {
      expect(
        screen.queryByRole("dialog", { name: "Cancel background job?" }),
      ).not.toBeInTheDocument();
    });
    expect(cancelMock).toHaveBeenLastCalledWith(
      "99999999-9999-4999-8999-999999999999",
      expect.objectContaining({ version: 2 }),
    );

    // Next page pagination passes offset=20; switching status tab resets offset=0.
    await user.click(screen.getByRole("button", { name: /Next/i }));
    await waitFor(() => {
      expect(listJobsMock).toHaveBeenLastCalledWith(
        expect.objectContaining({ offset: 20, limit: 20 }),
        expect.anything(),
      );
    });

    await user.click(screen.getByRole("tab", { name: /Failed/i }));
    await waitFor(() => {
      expect(listJobsMock).toHaveBeenLastCalledWith(
        expect.objectContaining({ status: "failed", offset: 0 }),
        expect.anything(),
      );
    });
  });

  it("handles invalid job IDs and 404 job_not_found gracefully on JobDetailPage", async () => {
    const jobsApi: JobsApiClient = {
      listJobs: vi.fn(),
      getJobsSummary: vi.fn(),
      getJobDetail: vi
        .fn()
        .mockRejectedValue(
          new ApiError({ status: 404, code: "job_not_found", message: "Job not found." }),
        ),
      enqueueMockJob: vi.fn(),
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };

    const { unmount } = renderInProviders(<JobDetailPage jobsApi={jobsApi} />, {
      initialEntry: "/jobs/not-a-valid-uuid",
      routePath: ROUTES.JOB_DETAIL,
    });
    expect(
      await screen.findByRole("heading", { name: "Invalid Job Identifier" }),
    ).toBeInTheDocument();
    expect(jobsApi.getJobDetail).not.toHaveBeenCalled();
    unmount();

    renderInProviders(<JobDetailPage jobsApi={jobsApi} />, {
      initialEntry: "/jobs/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
      routePath: ROUTES.JOB_DETAIL,
    });
    expect(await screen.findByRole("heading", { name: "Job Not Found" })).toBeInTheDocument();
  });

  it("preserves acronyms in job labels, keeps non-breaking AM/PM timestamps, expands worker disclosure with Capacity N, and toggles mobile detailed filters", async () => {
    const user = userEvent.setup();

    expect(formatJobTypeLabel("media.tts_render")).toBe("Media TTS Render");
    expect(formatJobTypeLabel("ai.api_url_json_oauth_id")).toBe("AI API URL JSON OAuth ID");
    expect(formatJobTimestampLocal("2026-12-31T09:50:00Z")).toMatch(/\u00A0(AM|PM)$/);
    expect(formatJobTimestampCompact("2026-12-31T09:50:00Z")).toMatch(/\u00A0(AM|PM)$/);

    const jobsApi: JobsApiClient = {
      listJobs: vi.fn(async () => ({
        items: [makeJob({ job_type: "media.tts_render", status: "running", progress_percent: 40 })],
        pagination: { total: 1, limit: 20, offset: 0 },
        counts_by_status: makeCounts({ running: 1 }),
      })),
      getJobsSummary: vi.fn(async () =>
        makeSummary({
          counts_by_status: makeCounts({ running: 1 }),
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
                worker_name: "vf-worker-arm64-01",
                status: "busy",
                is_online: true,
                is_stale: false,
                concurrency_limit: 1,
                supported_job_types: ["media.tts_render"],
                current_job_id: null,
                started_at: "2026-12-31T09:00:00Z",
                last_heartbeat_at: "2026-12-31T09:52:48Z",
              },
            ],
          },
          observed_at: "2026-12-31T09:53:00Z",
        }),
      ),
      getJobDetail: vi.fn(),
      enqueueMockJob: vi.fn(),
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };

    renderInProviders(<JobsDashboardPage jobsApi={jobsApi} pollIntervalMs={15_000} />);

    expect(await screen.findByText("Auto-refresh · 15s")).toBeInTheDocument();
    expect(screen.getAllByText("Media TTS Render").length).toBeGreaterThanOrEqual(1);

    // Worker details start collapsed so jobs are immediately reachable; disclosure reveals Capacity 1.
    const workerToggle = screen.getByRole("button", { name: /Workers \(1\)/i });
    expect(workerToggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("vf-worker-arm64-01")).not.toBeInTheDocument();

    await user.click(workerToggle);
    expect(workerToggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("vf-worker-arm64-01")).toBeInTheDocument();
    expect(screen.getByText("Capacity 1")).toBeInTheDocument();
    expect(screen.queryByText(/cap 1/i)).not.toBeInTheDocument();

    // Collapsible mobile detailed filters button tracks active filter count.
    const filtersToggle = screen.getByRole("button", { name: /^Filters$/i });
    expect(filtersToggle).toHaveAttribute("aria-expanded", "false");
    await user.click(filtersToggle);
    expect(filtersToggle).toHaveAttribute("aria-expanded", "true");
    await user.type(screen.getByLabelText("Job type"), "media.tts_render");
    expect(screen.getByRole("button", { name: /Filters \(1\)/i })).toBeInTheDocument();
  });

  it("renders draining, stale, offline, and previously-loaded-then-failed worker fleet states truthfully", async () => {
    const user = userEvent.setup();
    let mode: "draining" | "stale" | "offline" | "error" = "draining";

    const jobsApi: JobsApiClient = {
      listJobs: vi.fn(async () => ({
        items: [],
        pagination: { total: 0, limit: 20, offset: 0 },
        counts_by_status: makeCounts(),
      })),
      getJobsSummary: vi.fn(async () => {
        if (mode === "error") {
          throw new ApiError({
            status: 503,
            code: "service_unavailable",
            message: "Worker telemetry temporarily unreachable.",
          });
        }
        if (mode === "draining") {
          return makeSummary({
            workers: {
              online_count: 1,
              busy_count: 0,
              idle_count: 0,
              draining_count: 1,
              offline_count: 0,
              stale_count: 0,
              stale_threshold_seconds: 90,
              items: [
                {
                  worker_name: "vf-drain-1",
                  status: "draining",
                  is_online: true,
                  is_stale: false,
                  concurrency_limit: 1,
                  supported_job_types: ["mock_noop"],
                  current_job_id: null,
                  started_at: "2026-12-31T08:00:00Z",
                  last_heartbeat_at: "2026-12-31T09:52:50Z",
                },
              ],
            },
          });
        }
        if (mode === "stale") {
          return makeSummary({
            workers: {
              online_count: 0,
              busy_count: 0,
              idle_count: 0,
              draining_count: 0,
              offline_count: 0,
              stale_count: 1,
              stale_threshold_seconds: 90,
              items: [
                {
                  worker_name: "vf-stale-1",
                  status: "idle",
                  is_online: false,
                  is_stale: true,
                  concurrency_limit: 1,
                  supported_job_types: ["mock_noop"],
                  current_job_id: null,
                  started_at: "2026-12-31T08:00:00Z",
                  last_heartbeat_at: "2026-12-31T09:45:00Z",
                },
              ],
            },
          });
        }
        return makeSummary({
          workers: {
            online_count: 0,
            busy_count: 0,
            idle_count: 0,
            draining_count: 0,
            offline_count: 1,
            stale_count: 0,
            stale_threshold_seconds: 90,
            items: [
              {
                worker_name: "vf-offline-1",
                status: "offline",
                is_online: false,
                is_stale: false,
                concurrency_limit: 1,
                supported_job_types: ["mock_noop"],
                current_job_id: null,
                started_at: "2026-12-31T08:00:00Z",
                last_heartbeat_at: "2026-12-31T09:40:00Z",
              },
            ],
          },
        });
      }),
      getJobDetail: vi.fn(),
      enqueueMockJob: vi.fn(),
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };

    renderInProviders(<JobsDashboardPage jobsApi={jobsApi} pollIntervalMs={600_000} />);

    // 1. Draining + paused auto-refresh when idle
    expect(await screen.findByText("1 Draining")).toBeInTheDocument();
    expect(screen.getByText("Auto-refresh paused")).toBeInTheDocument();

    // 2. Stale worker warning visible without expanding disclosure
    mode = "stale";
    await user.click(screen.getByRole("button", { name: "Refresh jobs and worker status" }));
    expect(await screen.findByText("1 Stale · 0 Online")).toBeInTheDocument();
    expect(screen.getByText(/90s heartbeat window/i)).toBeInTheDocument();

    // 3. Offline worker
    mode = "offline";
    await user.click(screen.getByRole("button", { name: "Refresh jobs and worker status" }));
    expect(await screen.findByText("Workers Offline")).toBeInTheDocument();

    // 4. Previously loaded summary fails on refresh -> Last known badge preserved!
    mode = "error";
    await user.click(screen.getByRole("button", { name: "Refresh jobs and worker status" }));
    expect(await screen.findByText("Last known")).toBeInTheDocument();
  });

  it("gates the Run Mock Job button strictly on fresh backend mock_jobs_enabled capability", async () => {
    const user = userEvent.setup();
    let mockFlag = false;
    let shouldError = false;

    const jobsApi: JobsApiClient = {
      listJobs: vi.fn(async () => ({
        items: [],
        pagination: { total: 0, limit: 20, offset: 0 },
        counts_by_status: makeCounts(),
      })),
      getJobsSummary: vi.fn(async () => {
        if (shouldError) {
          throw new ApiError({
            status: 503,
            code: "service_unavailable",
            message: "Temporarily unavailable.",
          });
        }
        return makeSummary({ mock_jobs_enabled: mockFlag });
      }),
      getJobDetail: vi.fn(),
      enqueueMockJob: vi.fn(),
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };

    renderInProviders(<JobsDashboardPage jobsApi={jobsApi} pollIntervalMs={600_000} />);

    // Disabled by backend -> hidden completely
    expect(await screen.findByText("No Workers Registered")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /run mock job/i })).not.toBeInTheDocument();

    // Enabled by backend -> visible with Dev Only badge
    mockFlag = true;
    await user.click(screen.getByRole("button", { name: "Refresh jobs and worker status" }));
    const runMockBtn = await screen.findByRole("button", { name: /run mock job/i });
    expect(runMockBtn).toBeInTheDocument();
    expect(within(runMockBtn).getByText("Dev Only")).toBeInTheDocument();

    // Summary error -> safely hidden even if previous data had mock_jobs_enabled=true
    shouldError = true;
    await user.click(screen.getByRole("button", { name: "Refresh jobs and worker status" }));
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: /run mock job/i })).not.toBeInTheDocument();
    });
  });

  it("validates MockJobDialog inputs, prevents duplicate submit, reuses idempotency key on transient failure, and links to created job", async () => {
    const user = userEvent.setup();
    const createdJob = makeJob({
      id: "99999999-9999-4999-8999-999999999999",
      status: "queued",
      progress_percent: 0,
      progress_message: null,
    });
    const recordedKeys: string[] = [];
    let attempt = 0;

    const enqueueMock = vi.fn(async (payload) => {
      recordedKeys.push(payload.idempotency_key);
      attempt += 1;
      if (attempt === 1) {
        throw new ApiError({
          status: 503,
          code: "service_unavailable",
          message: "Temporary network error.",
        });
      }
      return {
        job: createdJob,
        idempotent_replay: false,
        channel_status_warning: null,
      };
    });

    const listMock = vi.fn(async () => ({
      items: attempt >= 2 ? [createdJob] : [],
      pagination: { total: attempt >= 2 ? 1 : 0, limit: 20, offset: 0 },
      counts_by_status: makeCounts({ queued: attempt >= 2 ? 1 : 0 }),
    }));

    const jobsApi: JobsApiClient = {
      listJobs: listMock,
      getJobsSummary: vi.fn(async () => makeSummary({ mock_jobs_enabled: true })),
      getJobDetail: vi.fn(),
      enqueueMockJob: enqueueMock,
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };

    renderInProviders(<JobsDashboardPage jobsApi={jobsApi} pollIntervalMs={600_000} />);

    const runBtn = await screen.findByRole("button", { name: /run mock job/i });
    await user.click(runBtn);

    const dialog = await screen.findByRole("dialog", { name: /run mock job/i });
    expect(
      within(dialog).getAllByText(/Simulated test job — no AI generation or publishing\./i).length,
    ).toBeGreaterThanOrEqual(1);

    // Client validation: out-of-range step delay rejected before network call
    const delayInput = within(dialog).getByLabelText(/step delay/i);
    await user.clear(delayInput);
    await user.type(delayInput, "2500");
    await user.click(within(dialog).getByRole("button", { name: /enqueue mock job/i }));
    expect(
      await within(dialog).findByText(/step delay must be a whole number between 0 and 2000 ms/i),
    ).toBeInTheDocument();
    expect(enqueueMock).not.toHaveBeenCalled();

    // Fix delay + select scenario + set label
    await user.selectOptions(
      within(dialog).getByLabelText(/simulation scenario/i),
      "temp_file_check",
    );
    expect(within(dialog).getByText(/small \(< 4 KiB\) synthetic artifact/i)).toBeInTheDocument();
    await user.type(within(dialog).getByLabelText(/label/i), "e2e-check");

    // Attempt 1 fails transiently -> dialog stays open with error
    await user.click(within(dialog).getByRole("button", { name: /enqueue mock job/i }));
    expect(await within(dialog).findByText(/unable to enqueue mock job/i)).toBeInTheDocument();
    expect(enqueueMock).toHaveBeenCalledTimes(1);

    // Retry unchanged -> MUST reuse exact same idempotency key!
    await user.click(within(dialog).getByRole("button", { name: /enqueue mock job/i }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog", { name: /run mock job/i })).not.toBeInTheDocument();
    });
    expect(enqueueMock).toHaveBeenCalledTimes(2);
    expect(recordedKeys[0]).toBe(recordedKeys[1]);

    // Notice shows direct link to newly created job and queries refreshed
    expect(await screen.findByText(/simulated mock job queued/i)).toBeInTheDocument();
    const viewLink = screen.getByRole("link", { name: /view job/i });
    expect(viewLink).toHaveAttribute("href", `/jobs/${createdJob.id}`);
  });

  it("evaluates mock capability and retry eligibility consistently with fail-closed semantics", () => {
    expect(
      resolveMockCapabilityState({
        summary: makeSummary({ mock_jobs_enabled: true }),
        isError: false,
        isFrontendProductionLocked: false,
      }),
    ).toBe("enabled");

    expect(
      resolveMockCapabilityState({
        summary: makeSummary({ mock_jobs_enabled: false }),
        isError: false,
        isFrontendProductionLocked: false,
      }),
    ).toBe("disabled");

    // Production lock overrides backend flag.
    expect(
      resolveMockCapabilityState({
        summary: makeSummary({ mock_jobs_enabled: true }),
        isError: false,
        isFrontendProductionLocked: true,
      }),
    ).toBe("disabled");

    // Missing, errored, or placeholder summary fails closed as unavailable.
    expect(
      resolveMockCapabilityState({
        summary: undefined,
        isError: false,
        isFrontendProductionLocked: false,
      }),
    ).toBe("unavailable");
    expect(
      resolveMockCapabilityState({
        summary: makeSummary({ mock_jobs_enabled: true }),
        isError: true,
        isFrontendProductionLocked: false,
      }),
    ).toBe("unavailable");
    expect(
      resolveMockCapabilityState({
        summary: makeSummary({ mock_jobs_enabled: true }),
        isError: false,
        isPlaceholderData: true,
        isFrontendProductionLocked: false,
      }),
    ).toBe("unavailable");

    // Simulated jobs fail closed unless mockCapability === "enabled".
    expect(
      evaluateJobRetryEligibility(
        { status: "failed", is_simulated: true },
        { mockCapability: "enabled" },
      ).allowed,
    ).toBe(true);
    expect(
      evaluateJobRetryEligibility(
        { status: "failed", is_simulated: true },
        { mockCapability: "disabled" },
      ),
    ).toMatchObject({ allowed: false, reason: "mock_disabled" });
    expect(
      evaluateJobRetryEligibility(
        { status: "cancelled", is_simulated: true },
        { mockCapability: "unavailable" },
      ),
    ).toMatchObject({ allowed: false, reason: "mock_capability_unavailable" });

    // Non-simulated real jobs remain retryable even when mocks are disabled or unavailable.
    expect(
      evaluateJobRetryEligibility(
        { status: "failed", is_simulated: false },
        { mockCapability: "disabled" },
      ).allowed,
    ).toBe(true);
    expect(
      evaluateJobRetryEligibility(
        { status: "cancelled", is_simulated: false },
        { mockCapability: "unavailable" },
      ).allowed,
    ).toBe(true);
    expect(
      evaluateJobRetryEligibility(
        { status: "failed", is_simulated: false },
        { mockCapability: "enabled", isChannelArchived: true },
      ),
    ).toMatchObject({ allowed: false, reason: "channel_archived" });
  });

  it("hides Retry on simulated jobs across desktop and mobile list views when mocks are disabled or unavailable while preserving real retries, cancellation, and historical viewing", async () => {
    const user = userEvent.setup();
    let summaryMode: "disabled" | "enabled" | "error" = "disabled";

    const failedSimulated = makeJob({
      id: "11111111-1111-4111-8111-000000000001",
      job_type: "mock_pipeline_simulation",
      is_simulated: true,
      status: "failed",
      last_error_code: "simulated_permanent_failure",
      last_error_message: "Simulated failure",
    });
    const runningSimulated = makeJob({
      id: "11111111-1111-4111-8111-000000000002",
      job_type: "mock_pipeline_simulation",
      is_simulated: true,
      status: "running",
      progress_percent: 45,
    });
    const failedReal = makeJob({
      id: "11111111-1111-4111-8111-000000000003",
      job_type: "video.render_short",
      is_simulated: false,
      status: "failed",
      last_error_code: "ffmpeg_failed",
      last_error_message: "Render exited non-zero",
    });

    const jobsApi: JobsApiClient = {
      listJobs: vi.fn(async () => ({
        items: [failedSimulated, runningSimulated, failedReal],
        pagination: { total: 3, limit: 20, offset: 0 },
        counts_by_status: makeCounts({ failed: 2, running: 1 }),
      })),
      getJobsSummary: vi.fn(async () => {
        if (summaryMode === "error") {
          throw new ApiError({
            status: 503,
            code: "service_unavailable",
            message: "Summary unavailable.",
          });
        }
        return makeSummary({
          counts_by_status: makeCounts({ failed: 2, running: 1 }),
          mock_jobs_enabled: summaryMode === "enabled",
        });
      }),
      getJobDetail: vi.fn(),
      enqueueMockJob: vi.fn(),
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };

    renderInProviders(<JobsDashboardPage jobsApi={jobsApi} pollIntervalMs={600_000} />);

    // 1. Disabled: historical simulated jobs stay visible, running simulated Cancel stays available,
    //    real job Retry stays available (2 buttons: desktop + mobile), simulated Retry is hidden!
    expect(await screen.findAllByText("Video Render Short")).toHaveLength(2);
    expect(screen.getAllByText("Mock Pipeline Simulation").length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByRole("button", { name: /run mock job/i })).not.toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /^Retry$/i })).toHaveLength(2); // only failedReal (desktop + mobile)
    expect(screen.getAllByRole("button", { name: /^Cancel$/i })).toHaveLength(2); // runningSimulated (desktop + mobile)

    // 2. Enabled: both failedReal and failedSimulated show Retry (4 buttons: 2 jobs x desktop+mobile).
    summaryMode = "enabled";
    await user.click(screen.getByRole("button", { name: "Refresh jobs and worker status" }));
    await waitFor(() => {
      expect(screen.getAllByRole("button", { name: /^Retry$/i })).toHaveLength(4);
    });

    // Open RetryJobDialog on failedSimulated while enabled, then flip summary to error/unavailable ->
    // confirm button disables and refuses to call retryJob!
    await user.click(screen.getAllByRole("button", { name: /^Retry$/i })[0]!);
    const dialog = await screen.findByRole("dialog", { name: "Retry background job?" });
    expect(within(dialog).getByRole("button", { name: "Create Retry Job" })).toBeEnabled();

    summaryMode = "error";
    await user.click(screen.getByRole("button", { name: "Refresh jobs and worker status" }));
    await waitFor(() => {
      expect(within(dialog).getByText(/Mock capability unavailable/i)).toBeInTheDocument();
      expect(within(dialog).getByRole("button", { name: "Unavailable" })).toBeDisabled();
    });
    expect(jobsApi.retryJob).not.toHaveBeenCalled();

    // Close dialog: simulated Retry buttons remain hidden (only real job Retry buttons remain).
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.getAllByRole("button", { name: /^Retry$/i })).toHaveLength(2);
  });

  it("enforces fail-closed mock retry capability on JobDetailPage without unnecessary summary calls for real or active jobs", async () => {
    const failedSimulatedDetail: JobDetail = {
      ...makeJob({
        id: "aaaaaaaa-1111-4111-8111-111111111111",
        is_simulated: true,
        status: "failed",
        last_error_code: "simulated_permanent_failure",
        last_error_message: "Simulated failure",
      }),
      input_payload: { scenario: "permanent_fail" },
      result_payload: null,
      latest_retry_job_id: null,
      attempts: [],
    };
    const failedRealDetail: JobDetail = {
      ...makeJob({
        id: "bbbbbbbb-2222-4222-8222-222222222222",
        job_type: "video.render_short",
        is_simulated: false,
        status: "failed",
        last_error_code: "render_error",
        last_error_message: "Render failed",
      }),
      input_payload: {},
      result_payload: null,
      latest_retry_job_id: null,
      attempts: [],
    };

    // Case A: Direct visit to failed simulated job when mocks are disabled -> hides Retry, shows note, keeps details viewable.
    const disabledApi: JobsApiClient = {
      listJobs: vi.fn(),
      getJobsSummary: vi.fn(async () => makeSummary({ mock_jobs_enabled: false })),
      getJobDetail: vi.fn(async () => failedSimulatedDetail),
      enqueueMockJob: vi.fn(),
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };
    const first = renderInProviders(
      <JobDetailPage jobsApi={disabledApi} pollIntervalMs={600_000} />,
      {
        initialEntry: `/jobs/${failedSimulatedDetail.id}`,
        routePath: ROUTES.JOB_DETAIL,
      },
    );
    expect(await screen.findByText(/Simulated retry disabled/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry Job" })).not.toBeInTheDocument();
    expect(screen.getByText("Execution Metadata")).toBeInTheDocument();
    expect(disabledApi.getJobsSummary).toHaveBeenCalledTimes(1);
    expect(disabledApi.getJobsSummary).toHaveBeenCalledWith(
      null,
      expect.objectContaining({ backgroundPoll: true }),
    );
    first.unmount();

    // Case B: Direct visit to failed simulated job when summary fails -> fails closed (hides Retry, shows unavailable note).
    const erroredApi: JobsApiClient = {
      listJobs: vi.fn(),
      getJobsSummary: vi
        .fn()
        .mockRejectedValue(
          new ApiError({ status: 503, code: "service_unavailable", message: "Unavailable" }),
        ),
      getJobDetail: vi.fn(async () => failedSimulatedDetail),
      enqueueMockJob: vi.fn(),
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };
    const second = renderInProviders(
      <JobDetailPage jobsApi={erroredApi} pollIntervalMs={600_000} />,
      {
        initialEntry: `/jobs/${failedSimulatedDetail.id}`,
        routePath: ROUTES.JOB_DETAIL,
      },
    );
    expect(await screen.findByText(/Simulated retry unavailable/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry Job" })).not.toBeInTheDocument();
    second.unmount();

    // Case C: Direct visit to failed non-simulated real job -> ZERO summary requests, Retry Job stays enabled!
    const realApi: JobsApiClient = {
      listJobs: vi.fn(),
      getJobsSummary: vi.fn(async () => makeSummary({ mock_jobs_enabled: false })),
      getJobDetail: vi.fn(async () => failedRealDetail),
      enqueueMockJob: vi.fn(),
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };
    renderInProviders(<JobDetailPage jobsApi={realApi} pollIntervalMs={600_000} />, {
      initialEntry: `/jobs/${failedRealDetail.id}`,
      routePath: ROUTES.JOB_DETAIL,
    });
    expect(await screen.findByRole("button", { name: "Retry Job" })).toBeInTheDocument();
    expect(realApi.getJobsSummary).not.toHaveBeenCalled();
  });

  it("renders refined MockJobDialog with single simulation notice, concise type labels, accessible inline validation, focus management, and 0ms delay support", async () => {
    const user = userEvent.setup();
    const createdJob = makeJob({
      id: "cccccccc-3333-4333-8333-333333333333",
      status: "queued",
      progress_percent: 0,
    });
    const enqueueMock = vi.fn(async () => ({
      job: createdJob,
      idempotent_replay: false,
      channel_status_warning: null,
    }));

    const jobsApi: JobsApiClient = {
      listJobs: vi.fn(async () => ({
        items: [],
        pagination: { total: 0, limit: 20, offset: 0 },
        counts_by_status: makeCounts(),
      })),
      getJobsSummary: vi.fn(async () => makeSummary({ mock_jobs_enabled: true })),
      getJobDetail: vi.fn(),
      enqueueMockJob: enqueueMock,
      cancelJob: vi.fn(),
      retryJob: vi.fn(),
    };

    renderInProviders(<JobsDashboardPage jobsApi={jobsApi} pollIntervalMs={600_000} />);

    await user.click(await screen.findByRole("button", { name: /run mock job/i }));
    const dialog = await screen.findByRole("dialog", { name: /run mock job/i });

    // Single prominent simulation notice (no duplication).
    expect(
      within(dialog).getAllByText(/Simulated test job — no AI generation or publishing\./i),
    ).toHaveLength(1);

    // Concise human-readable options with technical identifier preserved in helper text.
    const jobTypeSelect = within(dialog).getByLabelText(/mock job type/i);
    const optionTexts = within(jobTypeSelect)
      .getAllByRole("option")
      .map((opt) => opt.textContent);
    expect(optionTexts).toEqual(["Mock Pipeline Simulation", "Mock No-Op"]);
    expect(within(dialog).getByText("mock_pipeline_simulation")).toBeInTheDocument();

    // Empty numeric values are rejected with field-level aria-invalid, inline errors, and focus moved to first invalid field.
    const delayInput = within(dialog).getByLabelText(/step delay/i);
    const attemptsInput = within(dialog).getByLabelText(/max attempts/i);
    const timeoutInput = within(dialog).getByLabelText(/timeout/i);
    await user.clear(delayInput);
    await user.clear(attemptsInput);
    await user.clear(timeoutInput);
    await user.click(within(dialog).getByRole("button", { name: /enqueue mock job/i }));

    expect(delayInput).toHaveAttribute("aria-invalid", "true");
    expect(attemptsInput).toHaveAttribute("aria-invalid", "true");
    expect(timeoutInput).toHaveAttribute("aria-invalid", "true");
    expect(delayInput).toHaveFocus();
    expect(
      within(dialog).getByText(/step delay must be a whole number between 0 and 2000 ms/i),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(/max attempts must be a whole number between 1 and 5/i),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(/timeout must be a whole number between 5 and 300 seconds/i),
    ).toBeInTheDocument();
    expect(enqueueMock).not.toHaveBeenCalled();

    // Valid 0ms step delay + valid bounds submit cleanly!
    await user.type(delayInput, "0");
    await user.type(attemptsInput, "2");
    await user.type(timeoutInput, "30");
    await user.click(within(dialog).getByRole("button", { name: /enqueue mock job/i }));

    await waitFor(() => {
      expect(enqueueMock).toHaveBeenCalledWith(
        expect.objectContaining({
          job_type: "mock_pipeline_simulation",
          max_attempts: 2,
          timeout_seconds: 30,
          input_payload: {
            scenario: "succeed",
            step_delay_ms: 0,
          },
        }),
        expect.anything(),
      );
    });
  });
});
