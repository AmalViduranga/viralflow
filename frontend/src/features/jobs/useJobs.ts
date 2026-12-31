import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useRef } from "react";

import { JOBS_QUERY_KEYS } from "@/app/queryClient";
import { useAuth } from "@/hooks/useAuth";
import { isApiError, isAuthFailureError } from "@/services/apiError";
import { jobsApi as defaultJobsApi, type JobsApiClient } from "@/services/jobsApi";
import type {
  EnqueueMockJobRequest,
  JobDetail,
  JobListParams,
  JobListResponse,
  JobsOverviewSummaryResponse,
  JobSubmissionResponse,
  JobSummary,
} from "@/types/jobs";

export interface CancelJobMutationVariables {
  readonly jobId: string;
  readonly version: number;
  readonly reason?: string | null;
}

export interface RetryJobMutationVariables {
  readonly jobId: string;
  readonly version: number;
  readonly idempotencyKey?: string;
}

function normalizeListKeyParams(params: JobListParams): Record<string, unknown> {
  const statusKey = Array.isArray(params.status)
    ? params.status.join(",")
    : (params.status ?? null);
  return {
    channel_id: params.channel_id ?? null,
    status: statusKey,
    job_type: params.job_type ?? null,
    created_after: params.created_after ?? null,
    created_before: params.created_before ?? null,
    sort: params.sort ?? "created_at_desc",
    limit: params.limit ?? 20,
    offset: params.offset ?? 0,
  };
}

/**
 * Owner-scoped jobs list query supporting interactive fetches (initial load, filter
 * changes, manual refresh) and non-extending background polls (`X-ViralFlow-Background-Poll: 1`).
 */
export function useJobsList(params: JobListParams, api: JobsApiClient = defaultJobsApi) {
  const { handleUnauthorized } = useAuth();
  const nextBackgroundPollRef = useRef(false);
  const keyParams = normalizeListKeyParams(params);

  const query = useQuery<JobListResponse>({
    queryKey: JOBS_QUERY_KEYS.list(keyParams),
    queryFn: async ({ signal }) => {
      const isBackgroundPoll = nextBackgroundPollRef.current;
      nextBackgroundPollRef.current = false;
      try {
        return await api.listJobs(params, { signal, backgroundPoll: isBackgroundPoll });
      } catch (error) {
        if (isApiError(error) && isAuthFailureError(error)) {
          handleUnauthorized(error);
        }
        throw error;
      }
    },
    staleTime: 0,
  });

  const backgroundRefetch = useCallback(async () => {
    nextBackgroundPollRef.current = true;
    await query.refetch();
  }, [query]);

  return {
    ...query,
    backgroundRefetch,
  };
}

/**
 * Owner-scoped queue & worker summary query synchronized with Global Channel Selector.
 * Supports `backgroundPollDefault` for passive surfaces like OverviewPage so loading
 * Overview never triggers an unnecessary session extension.
 */
export function useJobsSummary(
  channelId: string | null,
  options?: {
    readonly api?: JobsApiClient;
    readonly enabled?: boolean;
    readonly backgroundPollDefault?: boolean;
    readonly staleTime?: number;
  },
) {
  const api = options?.api ?? defaultJobsApi;
  const enabled = options?.enabled ?? true;
  const backgroundPollDefault = options?.backgroundPollDefault ?? false;
  const staleTime = options?.staleTime ?? 0;
  const { handleUnauthorized } = useAuth();
  const nextBackgroundPollRef = useRef(false);

  const query = useQuery<JobsOverviewSummaryResponse>({
    queryKey: JOBS_QUERY_KEYS.summary(channelId),
    enabled,
    queryFn: async ({ signal }) => {
      const isBackgroundPoll = nextBackgroundPollRef.current || backgroundPollDefault;
      nextBackgroundPollRef.current = false;
      try {
        return await api.getJobsSummary(channelId, {
          signal,
          backgroundPoll: isBackgroundPoll,
        });
      } catch (error) {
        if (isApiError(error) && isAuthFailureError(error)) {
          handleUnauthorized(error);
        }
        throw error;
      }
    },
    staleTime,
  });

  const backgroundRefetch = useCallback(async () => {
    nextBackgroundPollRef.current = true;
    await query.refetch();
  }, [query]);

  return {
    ...query,
    backgroundRefetch,
  };
}

/**
 * Single owner-scoped job detail query with ordered attempt history.
 */
export function useJobDetail(jobId: string | undefined, api: JobsApiClient = defaultJobsApi) {
  const { handleUnauthorized } = useAuth();
  const nextBackgroundPollRef = useRef(false);

  const query = useQuery<JobDetail>({
    queryKey: JOBS_QUERY_KEYS.detail(jobId ?? ""),
    enabled: Boolean(jobId),
    queryFn: async ({ signal }) => {
      const isBackgroundPoll = nextBackgroundPollRef.current;
      nextBackgroundPollRef.current = false;
      try {
        return await api.getJobDetail(jobId!, { signal, backgroundPoll: isBackgroundPoll });
      } catch (error) {
        if (isApiError(error) && isAuthFailureError(error)) {
          handleUnauthorized(error);
        }
        throw error;
      }
    },
    staleTime: 0,
  });

  const backgroundRefetch = useCallback(async () => {
    nextBackgroundPollRef.current = true;
    await query.refetch();
  }, [query]);

  return {
    ...query,
    backgroundRefetch,
  };
}

/**
 * Idempotently enqueue a non-production mock verification job (`POST /api/v1/jobs/mock`).
 * Never automatically retries failed mutations.
 */
export function useEnqueueMockJobMutation(api: JobsApiClient = defaultJobsApi) {
  const queryClient = useQueryClient();
  const { handleUnauthorized } = useAuth();

  return useMutation<JobSubmissionResponse, unknown, EnqueueMockJobRequest>({
    retry: false,
    mutationFn: (payload) =>
      api.enqueueMockJob(payload, { idempotencyKey: payload.idempotency_key }),
    onSuccess: async (result) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: JOBS_QUERY_KEYS.lists() }),
        queryClient.invalidateQueries({ queryKey: JOBS_QUERY_KEYS.summaries() }),
        queryClient.invalidateQueries({ queryKey: JOBS_QUERY_KEYS.detail(result.job.id) }),
      ]);
    },
    onError: (error) => {
      if (isApiError(error) && isAuthFailureError(error)) {
        handleUnauthorized(error);
      }
    },
  });
}

/**
 * Cancel a queued, retry_scheduled, or running job with optimistic version checking.
 * Never automatically retries failed mutations.
 */
export function useCancelJobMutation(api: JobsApiClient = defaultJobsApi) {
  const queryClient = useQueryClient();
  const { handleUnauthorized } = useAuth();

  return useMutation<JobSummary, unknown, CancelJobMutationVariables>({
    retry: false,
    mutationFn: ({ jobId, version, reason }) => api.cancelJob(jobId, { version, reason }),
    onSuccess: async (updated) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: JOBS_QUERY_KEYS.lists() }),
        queryClient.invalidateQueries({ queryKey: JOBS_QUERY_KEYS.summaries() }),
        queryClient.invalidateQueries({ queryKey: JOBS_QUERY_KEYS.detail(updated.id) }),
      ]);
    },
    onError: (error) => {
      if (isApiError(error) && isAuthFailureError(error)) {
        handleUnauthorized(error);
      }
    },
  });
}

/**
 * Idempotently retry a terminal failed or cancelled job, creating a new linked logical job.
 * Never automatically retries failed mutations.
 */
export function useRetryJobMutation(api: JobsApiClient = defaultJobsApi) {
  const queryClient = useQueryClient();
  const { handleUnauthorized } = useAuth();

  return useMutation<JobSubmissionResponse, unknown, RetryJobMutationVariables>({
    retry: false,
    mutationFn: ({ jobId, version, idempotencyKey }) =>
      api.retryJob(jobId, { version, idempotency_key: idempotencyKey }, { idempotencyKey }),
    onSuccess: async (result, variables) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: JOBS_QUERY_KEYS.lists() }),
        queryClient.invalidateQueries({ queryKey: JOBS_QUERY_KEYS.summaries() }),
        queryClient.invalidateQueries({ queryKey: JOBS_QUERY_KEYS.detail(variables.jobId) }),
        queryClient.invalidateQueries({ queryKey: JOBS_QUERY_KEYS.detail(result.job.id) }),
      ]);
    },
    onError: (error) => {
      if (isApiError(error) && isAuthFailureError(error)) {
        handleUnauthorized(error);
      }
    },
  });
}
