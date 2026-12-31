import type { BadgeVariant } from "@/components/ui";
import { isApiError } from "@/services/apiError";
import type {
  JobAttemptStatus,
  JobSortOrder,
  JobsOverviewSummaryResponse,
  JobStatus,
  JobStatusCounts,
  JobSummary,
  MockJobType,
  MockPipelineScenario,
  WorkerFleetSummary,
  WorkerStatus,
} from "@/types/jobs";

export interface JobStatusMeta {
  readonly label: string;
  readonly shortLabel: string;
  readonly variant: BadgeVariant;
  readonly description: string;
}

export const JOB_STATUS_META: Record<JobStatus, JobStatusMeta> = {
  queued: {
    label: "Queued",
    shortLabel: "Queued",
    variant: "info",
    description: "Waiting for an eligible worker to claim and execute.",
  },
  running: {
    label: "Running",
    shortLabel: "Running",
    variant: "accent",
    description: "Actively executing on an AI worker.",
  },
  retry_scheduled: {
    label: "Retry Scheduled",
    shortLabel: "Retry",
    variant: "warning",
    description: "Previous attempt failed transiently; waiting for backoff window.",
  },
  cancel_requested: {
    label: "Cancel Requested",
    shortLabel: "Cancelling",
    variant: "warning",
    description: "Cancellation requested while running; awaiting cooperative worker stop.",
  },
  completed: {
    label: "Completed",
    shortLabel: "Completed",
    variant: "success",
    description: "Execution finished successfully with validated output.",
  },
  failed: {
    label: "Failed",
    shortLabel: "Failed",
    variant: "error",
    description: "Terminated after a permanent error or exhausted retry attempts.",
  },
  cancelled: {
    label: "Cancelled",
    shortLabel: "Cancelled",
    variant: "default",
    description: "Cancelled by administrator, channel archival, or expiration.",
  },
};

export const JOB_ATTEMPT_STATUS_META: Record<
  JobAttemptStatus,
  { readonly label: string; readonly variant: BadgeVariant }
> = {
  running: { label: "Running", variant: "accent" },
  succeeded: { label: "Succeeded", variant: "success" },
  retryable_failed: { label: "Retryable Failure", variant: "warning" },
  permanent_failed: { label: "Permanent Failure", variant: "error" },
  timed_out: { label: "Timed Out", variant: "error" },
  cancelled: { label: "Cancelled", variant: "default" },
  lease_expired: { label: "Lease Expired", variant: "warning" },
};

export const WORKER_STATUS_META: Record<
  WorkerStatus,
  { readonly label: string; readonly variant: BadgeVariant }
> = {
  idle: { label: "Idle", variant: "success" },
  busy: { label: "Busy", variant: "accent" },
  draining: { label: "Draining", variant: "warning" },
  offline: { label: "Offline", variant: "default" },
};

export const JOB_SORT_OPTIONS: readonly { readonly value: JobSortOrder; readonly label: string }[] =
  [
    { value: "created_at_desc", label: "Newest first" },
    { value: "created_at_asc", label: "Oldest first" },
    { value: "priority_desc", label: "Highest priority" },
    { value: "scheduled_for_asc", label: "Next scheduled" },
  ] as const;

export interface MockPipelineScenarioMeta {
  readonly value: MockPipelineScenario;
  readonly label: string;
  readonly description: string;
  readonly defaultMaxAttempts: number;
  readonly defaultTimeoutSeconds: number;
  readonly defaultStepDelayMs: number;
}

export const MOCK_PIPELINE_SCENARIO_OPTIONS: readonly MockPipelineScenarioMeta[] = [
  {
    value: "succeed",
    label: "Succeed",
    description:
      "Runs four deterministic simulated stages (0% → 100%) and completes with a simulated result.",
    defaultMaxAttempts: 3,
    defaultTimeoutSeconds: 60,
    defaultStepDelayMs: 200,
  },
  {
    value: "transient_fail_then_succeed",
    label: "Transient Fail Then Succeed",
    description:
      "Fails attempt 1 with a retryable error, schedules automatic backoff, and succeeds on attempt 2.",
    defaultMaxAttempts: 3,
    defaultTimeoutSeconds: 60,
    defaultStepDelayMs: 200,
  },
  {
    value: "permanent_fail",
    label: "Permanent Fail",
    description:
      "Fails immediately with a non-retryable error so the job transitions straight to Failed.",
    defaultMaxAttempts: 3,
    defaultTimeoutSeconds: 60,
    defaultStepDelayMs: 100,
  },
  {
    value: "timeout",
    label: "Timeout",
    description:
      "Intentionally hangs past the execution deadline so the worker kills the subprocess and records a timeout.",
    defaultMaxAttempts: 1,
    defaultTimeoutSeconds: 10,
    defaultStepDelayMs: 200,
  },
  {
    value: "slow_cancellable",
    label: "Slow Cancellable",
    description:
      "Executes ten slow cooperative checkpoints so you can cancel the running job from the dashboard.",
    defaultMaxAttempts: 3,
    defaultTimeoutSeconds: 90,
    defaultStepDelayMs: 1000,
  },
  {
    value: "temp_file_check",
    label: "Temp File Check",
    description:
      "Writes a small (< 4 KiB) synthetic artifact inside the isolated attempt workspace and verifies cleanup.",
    defaultMaxAttempts: 3,
    defaultTimeoutSeconds: 60,
    defaultStepDelayMs: 150,
  },
] as const;

export const KNOWN_JOB_TYPE_LABELS: Record<string, string> = {
  mock_noop: "Mock No-Op",
  mock_pipeline_simulation: "Mock Pipeline Simulation",
};

const PRESERVED_ACRONYMS: Record<string, string> = {
  ai: "AI",
  api: "API",
  tts: "TTS",
  url: "URL",
  urls: "URLs",
  json: "JSON",
  oauth: "OAuth",
  id: "ID",
  ids: "IDs",
  uuid: "UUID",
  utc: "UTC",
  dst: "DST",
  mfa: "MFA",
  totp: "TOTP",
  http: "HTTP",
  https: "HTTPS",
  cpu: "CPU",
  ram: "RAM",
  ui: "UI",
  ux: "UX",
};

export function formatJobTypeLabel(jobType: string): string {
  const known = KNOWN_JOB_TYPE_LABELS[jobType];
  if (known) {
    return known;
  }
  return jobType
    .split(/[._-]+/)
    .filter(Boolean)
    .map((segment) => {
      const lower = segment.toLowerCase();
      return PRESERVED_ACRONYMS[lower] ?? segment.charAt(0).toUpperCase() + segment.slice(1);
    })
    .join(" ");
}

export function formatShortJobId(jobId: string): string {
  if (jobId.length <= 12) {
    return jobId;
  }
  return `${jobId.slice(0, 8)}…${jobId.slice(-4)}`;
}

export function getBrowserTimezoneName(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "Browser local";
  } catch {
    return "Browser local";
  }
}

export function formatJobTimestampLocal(iso: string | null | undefined): string {
  if (!iso) {
    return "—";
  }
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) {
    return "—";
  }
  return new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  })
    .format(parsed)
    .replace(/\s+(AM|PM)$/i, "\u00A0$1");
}

export function formatJobTimestampCompact(iso: string | null | undefined): string {
  if (!iso) {
    return "—";
  }
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) {
    return "—";
  }
  return new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  })
    .format(parsed)
    .replace(/\s+(AM|PM)$/i, "\u00A0$1");
}

export function formatJobTimestampUtc(iso: string | null | undefined): string {
  if (!iso) {
    return "—";
  }
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) {
    return "—";
  }
  return `${parsed.toISOString().replace("T", " ").slice(0, 19)} UTC`;
}

export function formatDurationMs(durationMs: number | null | undefined): string {
  if (durationMs === null || durationMs === undefined || !Number.isFinite(durationMs)) {
    return "—";
  }
  if (durationMs < 0) {
    return "0 ms";
  }
  if (durationMs < 1000) {
    return `${Math.round(durationMs)} ms`;
  }
  const totalSeconds = durationMs / 1000;
  if (totalSeconds < 60) {
    return `${totalSeconds.toFixed(1)}s`;
  }
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = Math.round(totalSeconds % 60);
  if (minutes < 60) {
    return `${minutes}m ${seconds}s`;
  }
  const hours = Math.floor(minutes / 60);
  const remMinutes = minutes % 60;
  return `${hours}h ${remMinutes}m`;
}

export function computeJobDurationMs(
  startedAt: string | null | undefined,
  completedAt: string | null | undefined,
): number | null {
  if (!startedAt || !completedAt) {
    return null;
  }
  const startMs = Date.parse(startedAt);
  const endMs = Date.parse(completedAt);
  if (Number.isNaN(startMs) || Number.isNaN(endMs) || endMs < startMs) {
    return null;
  }
  return endMs - startMs;
}

/**
 * Convert a browser `<input type="date">` (`YYYY-MM-DD`) to an explicit UTC ISO-8601
 * start-of-day timestamp in the user's browser timezone.
 */
export function localDateStartToUtcIso(dateStr: string): string | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(dateStr.trim());
  if (!match) {
    return null;
  }
  const year = Number.parseInt(match[1] ?? "", 10);
  const month = Number.parseInt(match[2] ?? "", 10) - 1;
  const day = Number.parseInt(match[3] ?? "", 10);
  const localStart = new Date(year, month, day, 0, 0, 0, 0);
  if (Number.isNaN(localStart.getTime())) {
    return null;
  }
  return localStart.toISOString();
}

/**
 * Convert a browser `<input type="date">` (`YYYY-MM-DD`) to an explicit UTC ISO-8601
 * end-of-day timestamp (`23:59:59.999` local) in the user's browser timezone.
 */
export function localDateEndToUtcIso(dateStr: string): string | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(dateStr.trim());
  if (!match) {
    return null;
  }
  const year = Number.parseInt(match[1] ?? "", 10);
  const month = Number.parseInt(match[2] ?? "", 10) - 1;
  const day = Number.parseInt(match[3] ?? "", 10);
  const localEnd = new Date(year, month, day, 23, 59, 59, 999);
  if (Number.isNaN(localEnd.getTime())) {
    return null;
  }
  return localEnd.toISOString();
}

/**
 * Owner-approved Issue #49 Neon-safe polling eligibility:
 * Poll at 15s ONLY while `queued`, `running`, or `cancel_requested` jobs exist.
 * Intentionally EXCLUDES `retry_scheduled` so backoff-waiting or idle queues never
 * keep Neon compute awake indefinitely.
 */
export function countPollingEligibleJobs(counts: JobStatusCounts | null | undefined): number {
  if (!counts) {
    return 0;
  }
  return counts.queued + counts.running + counts.cancel_requested;
}

export function isJobCancellable(status: JobStatus): boolean {
  return status === "queued" || status === "retry_scheduled" || status === "running";
}

export function isJobRetryable(status: JobStatus): boolean {
  return status === "failed" || status === "cancelled";
}

export type MockCapabilityState = "enabled" | "disabled" | "unavailable";

export function isFrontendMockProductionLocked(): boolean {
  return (
    String((import.meta.env as Record<string, unknown>).VITE_APP_ENV ?? "")
      .trim()
      .toLowerCase() === "production"
  );
}

/**
 * Resolve backend mock-job capability with fail-closed semantics:
 * - `"disabled"` when frontend production lock is active or backend reports `mock_jobs_enabled === false`.
 * - `"unavailable"` when authoritative summary data is missing, errored, or placeholder data.
 * - `"enabled"` ONLY when fresh scoped summary data explicitly reports `mock_jobs_enabled === true`.
 */
export function resolveMockCapabilityState(options: {
  readonly summary: Pick<JobsOverviewSummaryResponse, "mock_jobs_enabled"> | undefined;
  readonly isError: boolean;
  readonly isPlaceholderData?: boolean;
  readonly isFrontendProductionLocked?: boolean;
}): MockCapabilityState {
  const prodLocked = options.isFrontendProductionLocked ?? isFrontendMockProductionLocked();
  if (prodLocked) {
    return "disabled";
  }
  if (options.isError || options.isPlaceholderData || !options.summary) {
    return "unavailable";
  }
  return options.summary.mock_jobs_enabled === true ? "enabled" : "disabled";
}

export interface JobRetryEligibility {
  readonly allowed: boolean;
  readonly reason:
    | "allowed"
    | "not_retryable_status"
    | "channel_archived"
    | "mock_disabled"
    | "mock_capability_unavailable";
  readonly message: string | null;
}

/**
 * Shared retry eligibility rule used consistently across JobsDashboardPage (desktop
 * table & mobile cards), JobDetailPage, and RetryJobDialog.
 * - Real (non-simulated) jobs follow standard lifecycle & channel rules regardless of mock state.
 * - Simulated mock jobs fail closed unless backend capability is explicitly `"enabled"`.
 */
export function evaluateJobRetryEligibility(
  job: Pick<JobSummary, "status" | "is_simulated">,
  options: {
    readonly mockCapability: MockCapabilityState;
    readonly isChannelArchived?: boolean;
  },
): JobRetryEligibility {
  if (!isJobRetryable(job.status)) {
    return {
      allowed: false,
      reason: "not_retryable_status",
      message: "Only terminal Failed or Cancelled jobs can be retried.",
    };
  }
  if (options.isChannelArchived) {
    return {
      allowed: false,
      reason: "channel_archived",
      message:
        "Archived channels cannot accept retried jobs. Reactivate and resume the channel first.",
    };
  }
  if (job.is_simulated) {
    if (options.mockCapability === "disabled") {
      return {
        allowed: false,
        reason: "mock_disabled",
        message:
          "Simulated mock jobs cannot be retried because mock execution is disabled in this environment.",
      };
    }
    if (options.mockCapability !== "enabled") {
      return {
        allowed: false,
        reason: "mock_capability_unavailable",
        message:
          "Mock job capability could not be verified. Refresh to check whether simulated retries are enabled.",
      };
    }
  }
  return {
    allowed: true,
    reason: "allowed",
    message: null,
  };
}

export type WorkerFleetCondition =
  | "none_registered"
  | "online_busy"
  | "online_idle"
  | "online_draining"
  | "all_stale"
  | "all_offline";

export function classifyWorkerFleet(fleet: WorkerFleetSummary | null | undefined): {
  readonly condition: WorkerFleetCondition;
  readonly label: string;
  readonly variant: BadgeVariant;
  readonly summary: string;
} {
  if (!fleet || fleet.items.length === 0) {
    return {
      condition: "none_registered",
      label: "No Workers Registered",
      variant: "default",
      summary: "No AI worker process has reported a heartbeat yet.",
    };
  }
  if (fleet.online_count > 0) {
    if (fleet.busy_count > 0) {
      return {
        condition: "online_busy",
        label: `${fleet.online_count} Online · ${fleet.busy_count} Busy`,
        variant: "accent",
        summary: `${fleet.busy_count} processing, ${fleet.idle_count} idle${
          fleet.draining_count > 0 ? `, ${fleet.draining_count} draining` : ""
        }.`,
      };
    }
    if (fleet.idle_count > 0) {
      return {
        condition: "online_idle",
        label: `${fleet.online_count} Online · Idle`,
        variant: "success",
        summary: `${fleet.idle_count} worker${fleet.idle_count === 1 ? "" : "s"} online and ready for supported jobs.`,
      };
    }
    return {
      condition: "online_draining",
      label: `${fleet.draining_count} Draining`,
      variant: "warning",
      summary: "Online workers are draining and will not claim new jobs.",
    };
  }
  if (fleet.stale_count > 0) {
    return {
      condition: "all_stale",
      label: `${fleet.stale_count} Stale · 0 Online`,
      variant: "warning",
      summary: `Last recorded heartbeat exceeded the ${fleet.stale_threshold_seconds}s freshness window.`,
    };
  }
  return {
    condition: "all_offline",
    label: "Workers Offline",
    variant: "default",
    summary: `${fleet.offline_count} recorded worker${fleet.offline_count === 1 ? "" : "s"} exited cleanly and are offline.`,
  };
}

/**
 * Generate a safe ASCII idempotency key (`<= 128` chars) scoped to a single
 * confirmed retry interaction so repeating an ambiguous network failure reuses the same key.
 */
export function createRetryIdempotencyKey(jobId: string, version: number): string {
  const shortJob = jobId.replace(/[^a-zA-Z0-9]/g, "").slice(0, 12) || "job";
  const nonce =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID().replace(/-/g, "").slice(0, 16)
      : `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`;
  return `ui-retry:${shortJob}:v${version}:${nonce}`;
}

export function createMockJobIdempotencyKey(channelId: string, jobType: MockJobType): string {
  const shortChannel = channelId.replace(/[^a-zA-Z0-9]/g, "").slice(0, 12) || "ch";
  const shortType = jobType === "mock_noop" ? "noop" : "sim";
  const nonce =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID().replace(/-/g, "").slice(0, 16)
      : `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`;
  return `ui-mock:${shortChannel}:${shortType}:${nonce}`;
}

export function formatJobApiError(error: unknown, fallback: string): string {
  if (!isApiError(error)) {
    return fallback;
  }
  switch (error.code) {
    case "version_conflict":
      return "This job changed while you were viewing it. The latest state has been refreshed—please review before confirming again.";
    case "active_retry_already_exists":
      return "An active retry job already exists for this job.";
    case "invalid_job_state":
      return error.message || "The job's current status does not allow this action.";
    case "channel_archived":
      return "This channel is archived and cannot accept retried jobs. Reactivate and resume the channel first.";
    case "job_idempotency_conflict":
      return "A conflicting idempotency key was detected for a different payload. Review your inputs and try again.";
    case "mock_jobs_disabled":
      return "Mock jobs are disabled in this environment.";
    case "channel_queue_limit_reached":
      return "This channel has reached its maximum queued job limit (25). Wait for active jobs to finish or cancel queued work.";
    case "queue_capacity_exceeded":
      return "The global background queue is at capacity (200 queued jobs). Try again once capacity frees up.";
    case "rate_limited":
      return error.retryAfterSeconds !== null && error.retryAfterSeconds > 0
        ? `Too many job actions. Please wait ${error.retryAfterSeconds} seconds before trying again.`
        : "Too many job actions. Please wait briefly before trying again.";
    case "csrf_failed":
      return "Security token verification failed. Please try your action again.";
    case "origin_not_allowed":
      return "Request origin was rejected by the server.";
    case "job_not_found":
      return "This job could not be found or is no longer accessible.";
    case "channel_not_found":
      return "The selected channel could not be found or is no longer accessible.";
    case "service_unavailable":
      return "The background job service is temporarily unavailable. Please try again shortly.";
    default:
      return error.message || fallback;
  }
}

export function safeFormatJson(value: Record<string, unknown> | null | undefined): string {
  if (value === null || value === undefined) {
    return "null";
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return "{}";
  }
}
