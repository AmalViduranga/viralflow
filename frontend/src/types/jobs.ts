/**
 * Strict TypeScript contracts matching ViralFlow VF-043 backend schemas
 * (`backend/app/api/routes/jobs.py` & `docs/api/jobs-api.md`).
 *
 * Never stores private job data in browser storage or exposes internal worker
 * identifiers, lease tokens, or credentials.
 */

export type JobStatus =
  | "queued"
  | "running"
  | "retry_scheduled"
  | "cancel_requested"
  | "completed"
  | "failed"
  | "cancelled";

export const ALL_JOB_STATUSES: readonly JobStatus[] = [
  "queued",
  "running",
  "retry_scheduled",
  "cancel_requested",
  "completed",
  "failed",
  "cancelled",
] as const;

export type JobAttemptStatus =
  | "running"
  | "succeeded"
  | "retryable_failed"
  | "permanent_failed"
  | "timed_out"
  | "cancelled"
  | "lease_expired";

export type WorkerStatus = "idle" | "busy" | "draining" | "offline";

export type JobSortOrder =
  "created_at_desc" | "created_at_asc" | "priority_desc" | "scheduled_for_asc";

export interface JobPaginationMeta {
  readonly total: number;
  readonly limit: number;
  readonly offset: number;
}

export interface JobStatusCounts {
  readonly queued: number;
  readonly running: number;
  readonly retry_scheduled: number;
  readonly cancel_requested: number;
  readonly completed: number;
  readonly failed: number;
  readonly cancelled: number;
}

export interface JobSummary {
  readonly id: string;
  readonly channel_id: string;
  readonly channel_slug: string;
  readonly channel_display_name: string;
  readonly job_type: string;
  readonly is_simulated: boolean;
  readonly status: JobStatus;
  readonly priority: number;
  readonly idempotency_key: string;
  readonly retried_from_job_id: string | null;
  readonly progress_percent: number;
  readonly progress_message: string | null;
  readonly attempt_count: number;
  readonly max_attempts: number;
  readonly timeout_seconds: number;
  readonly scheduled_for: string;
  readonly expires_at: string | null;
  readonly execution_deadline_at: string | null;
  readonly last_heartbeat_at: string | null;
  readonly last_error_code: string | null;
  readonly last_error_message: string | null;
  readonly cancel_requested_at: string | null;
  readonly cancel_reason: string | null;
  readonly started_at: string | null;
  readonly completed_at: string | null;
  readonly created_at: string;
  readonly updated_at: string;
  readonly version: number;
}

export interface JobAttemptSummary {
  readonly id: string;
  readonly attempt_number: number;
  readonly worker_name: string;
  readonly status: JobAttemptStatus;
  readonly started_at: string;
  readonly finished_at: string | null;
  readonly duration_ms: number | null;
  readonly error_code: string | null;
  readonly error_message: string | null;
  readonly retryable: boolean | null;
  readonly result_summary: Record<string, unknown> | null;
  readonly created_at: string;
}

export interface JobDetail extends JobSummary {
  readonly input_payload: Record<string, unknown>;
  readonly result_payload: Record<string, unknown> | null;
  readonly latest_retry_job_id: string | null;
  readonly attempts: readonly JobAttemptSummary[];
}

export interface JobListResponse {
  readonly items: readonly JobSummary[];
  readonly pagination: JobPaginationMeta;
  readonly counts_by_status: JobStatusCounts;
}

export interface JobSummaryScope {
  readonly channel_id: string | null;
}

export interface JobCapacitySummary {
  readonly queued_global: number;
  readonly max_queued_global: number;
  readonly queued_channel: number | null;
  readonly max_queued_per_channel: number;
  readonly max_active_per_channel: number;
}

export interface WorkerStatusItem {
  readonly worker_name: string;
  readonly status: WorkerStatus;
  readonly is_online: boolean;
  readonly is_stale: boolean;
  readonly concurrency_limit: number;
  readonly supported_job_types: readonly string[];
  readonly current_job_id: string | null;
  readonly started_at: string;
  readonly last_heartbeat_at: string;
}

export interface WorkerFleetSummary {
  readonly online_count: number;
  readonly busy_count: number;
  readonly idle_count: number;
  readonly draining_count: number;
  readonly offline_count: number;
  readonly stale_count: number;
  readonly stale_threshold_seconds: number;
  readonly items: readonly WorkerStatusItem[];
}

export interface JobsOverviewSummaryResponse {
  readonly scope: JobSummaryScope;
  readonly counts_by_status: JobStatusCounts;
  readonly active_jobs_count: number;
  readonly capacity: JobCapacitySummary;
  readonly workers: WorkerFleetSummary;
  readonly unclaimable_queued_count: number;
  readonly mock_jobs_enabled: boolean;
  readonly observed_at: string;
}

export type MockJobType = "mock_noop" | "mock_pipeline_simulation";

export type MockPipelineScenario =
  | "succeed"
  | "transient_fail_then_succeed"
  | "permanent_fail"
  | "timeout"
  | "slow_cancellable"
  | "temp_file_check";

export interface MockNoopInputPayload {
  readonly label?: string;
}

export interface MockPipelineSimulationInputPayload {
  readonly scenario: MockPipelineScenario;
  readonly step_delay_ms?: number;
  readonly label?: string;
}

export interface EnqueueMockJobRequest {
  readonly channel_id: string;
  readonly job_type: MockJobType;
  readonly idempotency_key: string;
  readonly priority?: number;
  readonly max_attempts?: number;
  readonly timeout_seconds?: number;
  readonly input_payload: MockNoopInputPayload | MockPipelineSimulationInputPayload;
}

export interface CancelJobRequest {
  readonly version: number;
  readonly reason?: string | null;
}

export interface RetryJobRequest {
  readonly version: number;
  readonly idempotency_key?: string | null;
}

export interface JobSubmissionResponse {
  readonly job: JobSummary;
  readonly idempotent_replay: boolean;
  readonly channel_status_warning?: string | null;
}

export interface JobListParams {
  readonly channel_id?: string | null;
  readonly status?: JobStatus | readonly JobStatus[] | null;
  readonly job_type?: string | null;
  readonly created_after?: string | null;
  readonly created_before?: string | null;
  readonly sort?: JobSortOrder;
  readonly limit?: number;
  readonly offset?: number;
}
