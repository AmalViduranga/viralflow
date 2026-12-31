import { describe, expect, it, vi } from "vitest";

import {
  BACKGROUND_POLL_HEADER_NAME,
  createApiClient,
  CSRF_HEADER_NAME,
} from "@/services/apiClient";
import { ApiError } from "@/services/apiError";
import { createJobsApi, IDEMPOTENCY_KEY_HEADER_NAME } from "@/services/jobsApi";
import type {
  JobDetail,
  JobListResponse,
  JobsOverviewSummaryResponse,
  JobSubmissionResponse,
  JobSummary,
} from "@/types/jobs";

function jsonResponse(body: unknown, status = 200, headers?: Record<string, string>): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

const SAMPLE_JOB: JobSummary = {
  id: "11111111-1111-4111-8111-111111111111",
  channel_id: "22222222-2222-4222-8222-222222222222",
  channel_slug: "twistloop",
  channel_display_name: "TwistLoop",
  job_type: "mock_pipeline_simulation",
  is_simulated: true,
  status: "queued",
  priority: 50,
  idempotency_key: "mock-1",
  retried_from_job_id: null,
  progress_percent: 0,
  progress_message: null,
  attempt_count: 0,
  max_attempts: 3,
  timeout_seconds: 60,
  scheduled_for: "2026-12-31T08:00:00Z",
  expires_at: null,
  execution_deadline_at: null,
  last_heartbeat_at: null,
  last_error_code: null,
  last_error_message: null,
  cancel_requested_at: null,
  cancel_reason: null,
  started_at: null,
  completed_at: null,
  created_at: "2026-12-31T08:00:00Z",
  updated_at: "2026-12-31T08:00:00Z",
  version: 1,
};

describe("jobsApi typed HTTP client", () => {
  it("builds listJobs query params, clamps limit <= 50, and attaches X-ViralFlow-Background-Poll on polls", async () => {
    const fetchMock = vi.fn(async () =>
      jsonResponse({
        items: [SAMPLE_JOB],
        pagination: { total: 1, limit: 50, offset: 20 },
        counts_by_status: {
          queued: 1,
          running: 0,
          retry_scheduled: 0,
          cancel_requested: 0,
          completed: 0,
          failed: 0,
          cancelled: 0,
        },
      } satisfies JobListResponse),
    );
    const client = createApiClient({
      baseUrl: "/api/v1",
      fetchImpl: fetchMock,
      getCurrentOrigin: () => "https://studio.viralflow.invalid",
    });
    const api = createJobsApi(client);

    const res = await api.listJobs(
      {
        channel_id: SAMPLE_JOB.channel_id,
        status: ["queued", "running"],
        job_type: "MOCK_NOOP",
        created_after: "2026-12-30T00:00:00Z",
        created_before: "2026-12-31T23:59:59Z",
        sort: "priority_desc",
        limit: 99,
        offset: 20,
      },
      { backgroundPoll: true },
    );

    expect(res.items).toHaveLength(1);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [rawUrl, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(rawUrl).toContain("/api/v1/jobs?");
    expect(rawUrl).toContain(`channel_id=${SAMPLE_JOB.channel_id}`);
    expect(rawUrl).toContain("status=queued%2Crunning");
    expect(rawUrl).toContain("job_type=mock_noop");
    expect(rawUrl).toContain("sort=priority_desc");
    expect(rawUrl).toContain("limit=50");
    expect(rawUrl).toContain("offset=20");
    expect(init.credentials).toBe("include");
    const headers = new Headers(init.headers);
    expect(headers.get(BACKGROUND_POLL_HEADER_NAME)).toBe("1");
  });

  it("fetches channel-scoped summary and job detail with optional background poll header", async () => {
    const summaryPayload: JobsOverviewSummaryResponse = {
      scope: { channel_id: SAMPLE_JOB.channel_id },
      counts_by_status: {
        queued: 1,
        running: 0,
        retry_scheduled: 0,
        cancel_requested: 0,
        completed: 2,
        failed: 0,
        cancelled: 0,
      },
      active_jobs_count: 1,
      capacity: {
        queued_global: 1,
        max_queued_global: 200,
        queued_channel: 1,
        max_queued_per_channel: 25,
        max_active_per_channel: 1,
      },
      workers: {
        online_count: 1,
        busy_count: 0,
        idle_count: 1,
        draining_count: 0,
        offline_count: 0,
        stale_count: 0,
        stale_threshold_seconds: 90,
        items: [],
      },
      unclaimable_queued_count: 0,
      mock_jobs_enabled: true,
      observed_at: "2026-12-31T08:01:00Z",
    };

    const detailPayload: JobDetail = {
      ...SAMPLE_JOB,
      input_payload: { scenario: "succeed" },
      result_payload: null,
      latest_retry_job_id: null,
      attempts: [],
    };

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(summaryPayload))
      .mockResolvedValueOnce(jsonResponse(detailPayload));

    const client = createApiClient({
      baseUrl: "/api/v1",
      fetchImpl: fetchMock,
      getCurrentOrigin: () => "https://studio.viralflow.invalid",
    });
    const api = createJobsApi(client);

    const summary = await api.getJobsSummary(SAMPLE_JOB.channel_id, { backgroundPoll: true });
    expect(summary.scope.channel_id).toBe(SAMPLE_JOB.channel_id);
    const [summaryUrl, summaryInit] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(summaryUrl).toBe(`/api/v1/jobs/summary?channel_id=${SAMPLE_JOB.channel_id}`);
    expect(new Headers(summaryInit.headers).get(BACKGROUND_POLL_HEADER_NAME)).toBe("1");

    const detail = await api.getJobDetail(SAMPLE_JOB.id, { backgroundPoll: false });
    expect(detail.id).toBe(SAMPLE_JOB.id);
    const [detailUrl, detailInit] = fetchMock.mock.calls[1] as unknown as [string, RequestInit];
    expect(detailUrl).toBe(`/api/v1/jobs/${SAMPLE_JOB.id}`);
    expect(new Headers(detailInit.headers).get(BACKGROUND_POLL_HEADER_NAME)).toBeNull();
  });

  it("sends session CSRF on cancelJob and Idempotency-Key + session CSRF on retryJob (201 & 200 replay)", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse({ csrf_token: "sess-csrf-tok" }))
      .mockResolvedValueOnce(jsonResponse({ ...SAMPLE_JOB, status: "cancelled", version: 2 }, 200))
      .mockResolvedValueOnce(
        jsonResponse(
          {
            job: { ...SAMPLE_JOB, id: "33333333-3333-4333-8333-333333333333" },
            idempotent_replay: false,
          } satisfies JobSubmissionResponse,
          201,
        ),
      )
      .mockResolvedValueOnce(
        jsonResponse(
          {
            job: { ...SAMPLE_JOB, id: "33333333-3333-4333-8333-333333333333" },
            idempotent_replay: true,
          } satisfies JobSubmissionResponse,
          200,
        ),
      );

    const client = createApiClient({
      baseUrl: "/api/v1",
      fetchImpl: fetchMock,
      getCurrentOrigin: () => "https://studio.viralflow.invalid",
    });
    const api = createJobsApi(client);

    const cancelled = await api.cancelJob(SAMPLE_JOB.id, {
      version: 1,
      reason: "  operator stop  ",
    });
    expect(cancelled.status).toBe("cancelled");
    const [cancelUrl, cancelInit] = fetchMock.mock.calls[1] as unknown as [string, RequestInit];
    expect(cancelUrl).toBe(`/api/v1/jobs/${SAMPLE_JOB.id}/cancel`);
    expect(new Headers(cancelInit.headers).get(CSRF_HEADER_NAME)).toBe("sess-csrf-tok");
    expect(JSON.parse(String(cancelInit.body))).toEqual({
      version: 1,
      reason: "operator stop",
    });

    const created = await api.retryJob(
      SAMPLE_JOB.id,
      { version: 2 },
      { idempotencyKey: "ui-retry:abc" },
    );
    expect(created.idempotent_replay).toBe(false);
    const [retryUrl, retryInit] = fetchMock.mock.calls[2] as unknown as [string, RequestInit];
    expect(retryUrl).toBe(`/api/v1/jobs/${SAMPLE_JOB.id}/retry`);
    expect(new Headers(retryInit.headers).get(IDEMPOTENCY_KEY_HEADER_NAME)).toBe("ui-retry:abc");
    expect(new Headers(retryInit.headers).get(CSRF_HEADER_NAME)).toBe("sess-csrf-tok");

    const replayed = await api.retryJob(
      SAMPLE_JOB.id,
      { version: 2 },
      { idempotencyKey: "ui-retry:abc" },
    );
    expect(replayed.idempotent_replay).toBe(true);
    expect(replayed.job.id).toBe(created.job.id);
  });

  it("parses active_retry_already_exists existing_retry_job_id and 429 Retry-After without auto-retrying mutations", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse({ csrf_token: "sess-csrf-tok" }))
      .mockResolvedValueOnce(
        jsonResponse(
          {
            detail: {
              code: "active_retry_already_exists",
              message: "An active retry job already exists for this job.",
              existing_retry_job_id: "44444444-4444-4444-8444-444444444444",
            },
          },
          409,
        ),
      )
      .mockResolvedValueOnce(
        jsonResponse({ detail: { code: "rate_limited", message: "Too many requests." } }, 429, {
          "Retry-After": "42",
        }),
      );

    const client = createApiClient({
      baseUrl: "/api/v1",
      fetchImpl: fetchMock,
      getCurrentOrigin: () => "https://studio.viralflow.invalid",
    });
    const api = createJobsApi(client);

    await expect(api.retryJob(SAMPLE_JOB.id, { version: 2 })).rejects.toMatchObject({
      status: 409,
      code: "active_retry_already_exists",
      existingRetryJobId: "44444444-4444-4444-8444-444444444444",
    });

    try {
      await api.cancelJob(SAMPLE_JOB.id, { version: 2 });
      expect.unreachable("Expected 429 rate_limited error");
    } catch (error) {
      expect(error).toBeInstanceOf(ApiError);
      expect((error as ApiError).status).toBe(429);
      expect((error as ApiError).code).toBe("rate_limited");
      expect((error as ApiError).retryAfterSeconds).toBe(42);
    }

    // Strictly 3 fetch calls total (1 CSRF + 1 retry + 1 cancel — zero automatic mutation retries!).
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("enqueues mock jobs with session CSRF + Idempotency-Key and surfaces replay/conflict/disabled without auto-retry", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse({ csrf_token: "sess-csrf-tok" }))
      .mockResolvedValueOnce(
        jsonResponse(
          {
            job: SAMPLE_JOB,
            idempotent_replay: false,
            channel_status_warning: null,
          } satisfies JobSubmissionResponse,
          201,
        ),
      )
      .mockResolvedValueOnce(
        jsonResponse(
          {
            job: SAMPLE_JOB,
            idempotent_replay: true,
            channel_status_warning: null,
          } satisfies JobSubmissionResponse,
          200,
        ),
      )
      .mockResolvedValueOnce(
        jsonResponse(
          {
            detail: {
              code: "job_idempotency_conflict",
              message: "Idempotency key already used with different payload.",
            },
          },
          409,
        ),
      )
      .mockResolvedValueOnce(
        jsonResponse(
          {
            detail: {
              code: "mock_jobs_disabled",
              message: "Mock jobs are disabled in this environment.",
            },
          },
          403,
        ),
      );

    const client = createApiClient({
      baseUrl: "/api/v1",
      fetchImpl: fetchMock,
      getCurrentOrigin: () => "https://studio.viralflow.invalid",
    });
    const api = createJobsApi(client);

    const created = await api.enqueueMockJob({
      channel_id: SAMPLE_JOB.channel_id,
      job_type: "mock_pipeline_simulation",
      idempotency_key: "ui-mock:ch1:sim:1",
      max_attempts: 3,
      timeout_seconds: 60,
      input_payload: { scenario: "succeed", step_delay_ms: 200, label: "smoke" },
    });
    expect(created.idempotent_replay).toBe(false);
    const [mockUrl, mockInit] = fetchMock.mock.calls[1] as unknown as [string, RequestInit];
    expect(mockUrl).toBe("/api/v1/jobs/mock");
    expect(new Headers(mockInit.headers).get(CSRF_HEADER_NAME)).toBe("sess-csrf-tok");
    expect(new Headers(mockInit.headers).get(IDEMPOTENCY_KEY_HEADER_NAME)).toBe(
      "ui-mock:ch1:sim:1",
    );

    const replayed = await api.enqueueMockJob({
      channel_id: SAMPLE_JOB.channel_id,
      job_type: "mock_pipeline_simulation",
      idempotency_key: "ui-mock:ch1:sim:1",
      max_attempts: 3,
      timeout_seconds: 60,
      input_payload: { scenario: "succeed", step_delay_ms: 200, label: "smoke" },
    });
    expect(replayed.idempotent_replay).toBe(true);

    await expect(
      api.enqueueMockJob({
        channel_id: SAMPLE_JOB.channel_id,
        job_type: "mock_noop",
        idempotency_key: "ui-mock:ch1:sim:1",
        input_payload: {},
      }),
    ).rejects.toMatchObject({ status: 409, code: "job_idempotency_conflict" });

    await expect(
      api.enqueueMockJob({
        channel_id: SAMPLE_JOB.channel_id,
        job_type: "mock_noop",
        idempotency_key: "ui-mock:ch1:noop:2",
        input_payload: {},
      }),
    ).rejects.toMatchObject({ status: 403, code: "mock_jobs_disabled" });

    // 1 CSRF + 4 POST /jobs/mock — strictly zero automatic mutation retries!
    expect(fetchMock).toHaveBeenCalledTimes(5);
  });
});
