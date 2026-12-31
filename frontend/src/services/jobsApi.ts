import { apiClient, type ApiClient } from "@/services/apiClient";
import type {
  CancelJobRequest,
  EnqueueMockJobRequest,
  JobDetail,
  JobListParams,
  JobListResponse,
  JobsOverviewSummaryResponse,
  JobSubmissionResponse,
  JobSummary,
  RetryJobRequest,
} from "@/types/jobs";

export const IDEMPOTENCY_KEY_HEADER_NAME = "Idempotency-Key";
export const DEFAULT_JOBS_PAGE_LIMIT = 20;
export const MAX_JOBS_PAGE_LIMIT = 50;

export interface JobsReadOptions {
  readonly signal?: AbortSignal;
  readonly backgroundPoll?: boolean;
}

export interface RetryJobOptions {
  readonly idempotencyKey?: string;
  readonly signal?: AbortSignal;
}

export interface EnqueueMockJobOptions {
  readonly idempotencyKey?: string;
  readonly signal?: AbortSignal;
}

export interface JobsApiClient {
  listJobs: (params?: JobListParams, options?: JobsReadOptions) => Promise<JobListResponse>;
  getJobsSummary: (
    channelId?: string | null,
    options?: JobsReadOptions,
  ) => Promise<JobsOverviewSummaryResponse>;
  getJobDetail: (jobId: string, options?: JobsReadOptions) => Promise<JobDetail>;
  enqueueMockJob: (
    payload: EnqueueMockJobRequest,
    options?: EnqueueMockJobOptions,
  ) => Promise<JobSubmissionResponse>;
  cancelJob: (
    jobId: string,
    payload: CancelJobRequest,
    signal?: AbortSignal,
  ) => Promise<JobSummary>;
  retryJob: (
    jobId: string,
    payload: RetryJobRequest,
    options?: RetryJobOptions,
  ) => Promise<JobSubmissionResponse>;
}

function encodeSegment(segment: string): string {
  return encodeURIComponent(segment);
}

function buildJobsListQuery(params?: JobListParams): string {
  if (!params) {
    return "";
  }

  const searchParams = new URLSearchParams();
  if (params.channel_id && params.channel_id.trim() !== "") {
    searchParams.set("channel_id", params.channel_id.trim());
  }
  if (params.status) {
    const statusValue = typeof params.status === "string" ? params.status : params.status.join(",");
    if (statusValue.trim() !== "") {
      searchParams.set("status", statusValue);
    }
  }
  if (params.job_type && params.job_type.trim() !== "") {
    searchParams.set("job_type", params.job_type.trim().toLowerCase());
  }
  if (params.created_after && params.created_after.trim() !== "") {
    searchParams.set("created_after", params.created_after.trim());
  }
  if (params.created_before && params.created_before.trim() !== "") {
    searchParams.set("created_before", params.created_before.trim());
  }
  if (params.sort) {
    searchParams.set("sort", params.sort);
  }
  if (params.limit !== undefined) {
    const clamped = Math.min(MAX_JOBS_PAGE_LIMIT, Math.max(1, Math.trunc(params.limit)));
    searchParams.set("limit", String(clamped));
  }
  if (params.offset !== undefined && params.offset > 0) {
    searchParams.set("offset", String(Math.trunc(params.offset)));
  }

  const serialized = searchParams.toString();
  return serialized ? `?${serialized}` : "";
}

/**
 * Typed client for `/api/v1/jobs` reusing the shared same-origin cookie +
 * session-bound CSRF `ApiClient`.
 *
 * Security invariants:
 * - Never writes job payloads or worker status to browser storage.
 * - Sends `X-ViralFlow-Background-Poll: 1` when `backgroundPoll: true`.
 * - Never retries state-changing cancel/retry mutations automatically.
 */
export function createJobsApi(client: ApiClient = apiClient): JobsApiClient {
  return {
    listJobs(params, options) {
      return client.request<JobListResponse>(`/jobs${buildJobsListQuery(params)}`, {
        method: "GET",
        signal: options?.signal,
        backgroundPoll: options?.backgroundPoll,
      });
    },

    getJobsSummary(channelId, options) {
      const trimmedChannel = channelId?.trim();
      const query = trimmedChannel ? `?channel_id=${encodeURIComponent(trimmedChannel)}` : "";
      return client.request<JobsOverviewSummaryResponse>(`/jobs/summary${query}`, {
        method: "GET",
        signal: options?.signal,
        backgroundPoll: options?.backgroundPoll,
      });
    },

    getJobDetail(jobId, options) {
      return client.request<JobDetail>(`/jobs/${encodeSegment(jobId)}`, {
        method: "GET",
        signal: options?.signal,
        backgroundPoll: options?.backgroundPoll,
      });
    },

    enqueueMockJob(payload, options) {
      const resolvedKey = (options?.idempotencyKey ?? payload.idempotency_key).trim();
      const body: EnqueueMockJobRequest = {
        ...payload,
        idempotency_key: resolvedKey,
      };
      return client.request<JobSubmissionResponse>("/jobs/mock", {
        method: "POST",
        body,
        headers: { [IDEMPOTENCY_KEY_HEADER_NAME]: resolvedKey },
        csrfScope: "session",
        signal: options?.signal,
      });
    },

    cancelJob(jobId, payload, signal) {
      const trimmedReason = payload.reason?.trim();
      const body: CancelJobRequest = trimmedReason
        ? { version: payload.version, reason: trimmedReason }
        : { version: payload.version };
      return client.request<JobSummary>(`/jobs/${encodeSegment(jobId)}/cancel`, {
        method: "POST",
        body,
        csrfScope: "session",
        signal,
      });
    },

    retryJob(jobId, payload, options) {
      const keyFromPayload = payload.idempotency_key?.trim() || undefined;
      const keyFromOption = options?.idempotencyKey?.trim() || undefined;
      const resolvedKey = keyFromOption ?? keyFromPayload;

      const body: RetryJobRequest = resolvedKey
        ? { version: payload.version, idempotency_key: resolvedKey }
        : { version: payload.version };
      const headers = resolvedKey ? { [IDEMPOTENCY_KEY_HEADER_NAME]: resolvedKey } : undefined;

      return client.request<JobSubmissionResponse>(`/jobs/${encodeSegment(jobId)}/retry`, {
        method: "POST",
        body,
        headers,
        csrfScope: "session",
        signal: options?.signal,
      });
    },
  };
}

export const jobsApi = createJobsApi();
