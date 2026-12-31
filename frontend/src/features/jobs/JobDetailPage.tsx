import {
  ArrowLeft,
  ArrowUpRight,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  History,
  RefreshCw,
  RotateCcw,
  WifiOff,
  XCircle,
} from "lucide-react";
import { useCallback, useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router";

import { channelDetailPath, jobDetailPath, ROUTES } from "@/app/routes";
import { PageContainer } from "@/components/layout/PageContainer";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  Skeleton,
} from "@/components/ui";
import { CancelJobDialog, RetryJobDialog } from "@/features/jobs/JobActionDialogs";
import {
  computeJobDurationMs,
  evaluateJobRetryEligibility,
  formatDurationMs,
  formatJobApiError,
  formatJobTimestampLocal,
  formatJobTimestampUtc,
  formatJobTypeLabel,
  formatShortJobId,
  getBrowserTimezoneName,
  isJobCancellable,
  isJobRetryable,
  JOB_ATTEMPT_STATUS_META,
  JOB_STATUS_META,
  resolveMockCapabilityState,
  safeFormatJson,
} from "@/features/jobs/jobFormatters";
import { useJobDetail, useJobsSummary } from "@/features/jobs/useJobs";
import { ACTIVE_JOBS_POLL_INTERVAL_MS, useJobsPolling } from "@/features/jobs/useJobsPolling";
import { useActiveChannel } from "@/hooks/useActiveChannel";
import { isApiError } from "@/services/apiError";
import type { JobsApiClient } from "@/services/jobsApi";
import type { JobSubmissionResponse, JobSummary } from "@/types/jobs";

export interface JobDetailPageProps {
  readonly jobsApi?: JobsApiClient;
  readonly pollIntervalMs?: number;
}

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function CollapsibleJsonPanel({
  title,
  value,
  emptyLabel,
}: {
  readonly title: string;
  readonly value: Record<string, unknown> | null;
  readonly emptyLabel: string;
}) {
  const [expanded, setExpanded] = useState(false);

  return (
    <Card>
      <CardHeader className="py-3.5">
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded((prev) => !prev)}
          className="flex min-h-[44px] w-full cursor-pointer items-center justify-between gap-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] sm:min-h-[32px]"
        >
          <span className="font-display text-sm font-semibold text-foreground">{title}</span>
          <span className="inline-flex items-center gap-1.5 text-xs text-foreground-muted">
            <span>{value === null ? emptyLabel : expanded ? "Hide JSON" : "Show JSON"}</span>
            {expanded ? (
              <ChevronDown className="h-4 w-4" aria-hidden="true" />
            ) : (
              <ChevronRight className="h-4 w-4" aria-hidden="true" />
            )}
          </span>
        </button>
      </CardHeader>
      {expanded && (
        <CardContent className="border-t border-border/70 pt-3">
          {value === null ? (
            <p className="text-xs text-foreground-muted">{emptyLabel}</p>
          ) : (
            <pre className="max-h-80 overflow-x-auto whitespace-pre-wrap break-words rounded-xl border border-border bg-surface-secondary/70 p-3.5 font-mono text-xs leading-relaxed text-foreground">
              {safeFormatJson(value)}
            </pre>
          )}
        </CardContent>
      )}
    </Card>
  );
}

export function JobDetailPage({
  jobsApi,
  pollIntervalMs = ACTIVE_JOBS_POLL_INTERVAL_MS,
}: JobDetailPageProps = {}) {
  const { jobId } = useParams<{ jobId: string }>();
  const location = useLocation();
  const navigate = useNavigate();
  const { channels } = useActiveChannel();

  const isValidJobId = Boolean(jobId && UUID_PATTERN.test(jobId));
  const detailQuery = useJobDetail(isValidJobId ? jobId : undefined, jobsApi);
  const job = detailQuery.data;

  // Query backend mock capability ONLY when viewing a terminal retryable simulated job.
  // Reuses the cached workspace summary when navigating from /jobs, uses non-extending
  // requests on direct URL loads, and never polls on idle.
  const shouldCheckMockCapability = Boolean(job && job.is_simulated && isJobRetryable(job.status));
  const mockCapabilityQuery = useJobsSummary(null, {
    api: jobsApi,
    enabled: shouldCheckMockCapability,
    backgroundPollDefault: true,
    staleTime: 30_000,
  });
  const mockCapability = resolveMockCapabilityState({
    summary: mockCapabilityQuery.data,
    isError: mockCapabilityQuery.isError,
    isPlaceholderData: mockCapabilityQuery.isPlaceholderData,
  });

  const [copiedId, setCopiedId] = useState(false);
  const [cancelDialogOpen, setCancelDialogOpen] = useState(false);
  const [retryDialogOpen, setRetryDialogOpen] = useState(false);
  const [notice, setNotice] = useState<{
    readonly variant: "success" | "info";
    readonly title: string;
    readonly message: string;
    readonly linkJobId?: string;
  } | null>(null);

  // Active-only 15s polling (strictly queued, running, cancel_requested — excludes retry_scheduled!).
  const isDetailPollEligible =
    job !== undefined &&
    (job.status === "queued" || job.status === "running" || job.status === "cancel_requested");

  const handlePoll = useCallback(async () => {
    await detailQuery.backgroundRefetch();
  }, [detailQuery]);

  const polling = useJobsPolling({
    hasEligibleActiveJobs: isDetailPollEligible,
    enabled: isValidJobId && !detailQuery.isError,
    intervalMs: pollIntervalMs,
    onPoll: handlePoll,
  });

  const backTarget =
    typeof (location.state as { from?: unknown } | null)?.from === "string" &&
    (location.state as { from: string }).from.startsWith(ROUTES.JOBS)
      ? (location.state as { from: string }).from
      : ROUTES.JOBS;

  const browserTz = getBrowserTimezoneName();
  const owningChannel = job ? channels.find((ch) => ch.id === job.channel_id) : undefined;
  const isChannelArchived = owningChannel?.status === "archived";

  async function handleCopyId() {
    if (!job) return;
    try {
      await navigator.clipboard.writeText(job.id);
      setCopiedId(true);
      window.setTimeout(() => setCopiedId(false), 2000);
    } catch {
      // Clipboard may be unavailable in restricted contexts; fail quietly.
    }
  }

  function handleCancelSuccess(updated: JobSummary) {
    setNotice({
      variant: updated.status === "cancelled" ? "success" : "info",
      title: updated.status === "cancelled" ? "Job cancelled" : "Cancellation requested",
      message:
        updated.status === "cancelled"
          ? "The job has been cancelled immediately."
          : "Cooperative cancellation requested. The worker will stop on its next checkpoint.",
    });
  }

  function handleRetrySuccess(result: JobSubmissionResponse) {
    setNotice({
      variant: "success",
      title: result.idempotent_replay ? "Existing retry returned" : "Retry job queued",
      message: result.idempotent_replay
        ? `Returned existing linked retry job (${formatShortJobId(result.job.id)}).`
        : `Created linked retry job (${formatShortJobId(result.job.id)}).`,
      linkJobId: result.job.id,
    });
  }

  if (!isValidJobId) {
    return (
      <PageContainer
        title="Invalid Job Identifier"
        description="The requested job identifier is not a valid UUID."
        actions={
          <Link
            to={backTarget}
            className="inline-flex min-h-[44px] items-center gap-2 rounded-lg border border-border bg-surface-secondary px-3.5 text-sm font-medium text-foreground hover:bg-accent-surface hover:text-accent"
          >
            <ArrowLeft className="h-4 w-4" aria-hidden="true" />
            <span>Back to Jobs</span>
          </Link>
        }
      >
        <Alert variant="error" title="Invalid job ID">
          Check the link and return to the Jobs dashboard to select an existing job.
        </Alert>
      </PageContainer>
    );
  }

  if (detailQuery.isLoading && !job) {
    return (
      <PageContainer title="Job Details" description="Loading job execution details…">
        <div className="space-y-4" aria-busy="true">
          <Skeleton className="h-28 w-full rounded-2xl" />
          <Skeleton className="h-56 w-full rounded-2xl" />
        </div>
      </PageContainer>
    );
  }

  if (detailQuery.isError && !job) {
    const isNotFound = isApiError(detailQuery.error) && detailQuery.error.status === 404;
    return (
      <PageContainer
        title={isNotFound ? "Job Not Found" : "Unable to Load Job"}
        description={
          isNotFound
            ? "This job does not exist or is not accessible from your workspace."
            : "A temporary error prevented loading this job."
        }
        actions={
          <Link
            to={backTarget}
            className="inline-flex min-h-[44px] items-center gap-2 rounded-lg border border-border bg-surface-secondary px-3.5 text-sm font-medium text-foreground hover:bg-accent-surface hover:text-accent"
          >
            <ArrowLeft className="h-4 w-4" aria-hidden="true" />
            <span>Back to Jobs</span>
          </Link>
        }
      >
        <Alert
          variant={isNotFound ? "warning" : "error"}
          title={isNotFound ? "Job not found" : "Error loading job"}
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <span>{formatJobApiError(detailQuery.error, "Unable to load this job.")}</span>
            {!isNotFound && (
              <Button
                type="button"
                variant="secondary"
                size="sm"
                disabled={!polling.isOnline || detailQuery.isFetching}
                onClick={() => void detailQuery.refetch()}
              >
                Try again
              </Button>
            )}
          </div>
        </Alert>
      </PageContainer>
    );
  }

  if (!job) {
    return null;
  }

  const statusMeta = JOB_STATUS_META[job.status];
  const canCancel = isJobCancellable(job.status);
  const retryEligibility = evaluateJobRetryEligibility(job, { mockCapability });
  const canRetry = retryEligibility.allowed;
  const showSimulatedRetryBlockedNote =
    job.is_simulated &&
    isJobRetryable(job.status) &&
    !retryEligibility.allowed &&
    !mockCapabilityQuery.isLoading;
  const durationMs = computeJobDurationMs(job.started_at, job.completed_at);
  const showProgressBar = job.status === "running" || job.status === "cancel_requested";

  async function handleManualRefresh() {
    if (!polling.isOnline) {
      return;
    }
    if (shouldCheckMockCapability) {
      await Promise.all([detailQuery.refetch(), mockCapabilityQuery.refetch()]);
      return;
    }
    await detailQuery.refetch();
  }

  return (
    <PageContainer
      title={formatJobTypeLabel(job.job_type)}
      description={`${job.channel_display_name} · Background job inspection and attempt history.`}
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <Link
            to={backTarget}
            className="inline-flex min-h-[44px] items-center gap-1.5 rounded-lg border border-border bg-surface-secondary px-3 text-xs font-medium text-foreground hover:bg-accent-surface hover:text-accent sm:min-h-[40px]"
          >
            <ArrowLeft className="h-4 w-4" aria-hidden="true" />
            <span>Back to Jobs</span>
          </Link>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={!polling.isOnline || detailQuery.isFetching || mockCapabilityQuery.isFetching}
            aria-label="Refresh job details"
            onClick={() => void handleManualRefresh()}
            className="min-h-[44px] sm:min-h-[40px]"
          >
            <RefreshCw
              className={
                detailQuery.isFetching || mockCapabilityQuery.isFetching
                  ? "h-4 w-4 animate-spin"
                  : "h-4 w-4"
              }
              aria-hidden="true"
            />
            <span>Refresh</span>
          </Button>
          {canCancel && (
            <Button
              type="button"
              variant="destructive"
              size="sm"
              onClick={() => setCancelDialogOpen(true)}
              className="min-h-[44px] sm:min-h-[40px]"
            >
              <XCircle className="h-4 w-4" aria-hidden="true" />
              <span>{job.status === "running" ? "Request Cancel" : "Cancel Job"}</span>
            </Button>
          )}
          {canRetry && (
            <Button
              type="button"
              variant="primary"
              size="sm"
              onClick={() => setRetryDialogOpen(true)}
              className="min-h-[44px] sm:min-h-[40px]"
            >
              <RotateCcw className="h-4 w-4" aria-hidden="true" />
              <span>Retry Job</span>
            </Button>
          )}
        </div>
      }
    >
      {/* Status, ID Copy & Polling Indicator Row */}
      <div className="flex flex-wrap items-center justify-between gap-2.5 rounded-xl border border-border bg-card px-4 py-3">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <Badge variant={statusMeta.variant}>{statusMeta.label}</Badge>
          {job.is_simulated && <Badge variant="outline">Simulated</Badge>}
          <code className="break-all font-mono text-xs text-foreground-secondary">{job.id}</code>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label="Copy job ID"
            onClick={() => void handleCopyId()}
            className="h-8 px-2 text-xs"
          >
            {copiedId ? (
              <>
                <Check className="h-3.5 w-3.5 text-[var(--vf-success-fg)]" aria-hidden="true" />
                <span>Copied</span>
              </>
            ) : (
              <>
                <Copy className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Copy ID</span>
              </>
            )}
          </Button>
        </div>
        <Badge variant={polling.isPollingActive ? "accent" : "outline"}>
          {polling.statusLabel}
        </Badge>
      </div>

      {!polling.isOnline && (
        <Alert variant="warning" title="Browser offline">
          <div className="flex items-center gap-2">
            <WifiOff className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>Showing last loaded state. Reconnect to refresh this job.</span>
          </div>
        </Alert>
      )}

      {showSimulatedRetryBlockedNote && retryEligibility.message && (
        <Alert
          variant="info"
          title={
            retryEligibility.reason === "mock_disabled"
              ? "Simulated retry disabled"
              : "Simulated retry unavailable"
          }
        >
          {retryEligibility.message}
        </Alert>
      )}

      {notice && (
        <Alert variant={notice.variant} title={notice.title}>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span>{notice.message}</span>
            {notice.linkJobId && (
              <Button
                type="button"
                variant="secondary"
                size="sm"
                onClick={() => {
                  setNotice(null);
                  navigate(jobDetailPath(notice.linkJobId!), { state: { from: backTarget } });
                }}
              >
                <span>Open retry job</span>
                <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
              </Button>
            )}
          </div>
        </Alert>
      )}

      {/* Active Progress Bar */}
      {showProgressBar && (
        <Card>
          <CardContent className="space-y-2 py-4">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <span className="font-medium text-foreground">
                {job.progress_message ?? "Executing background job…"}
              </span>
              <span className="font-semibold tabular-nums text-foreground">
                {job.progress_percent}%
              </span>
            </div>
            <div
              role="progressbar"
              aria-label="Job execution progress"
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={job.progress_percent}
              className="h-2.5 w-full overflow-hidden rounded-full bg-surface-secondary"
            >
              <div
                className="h-full rounded-full bg-accent transition-[width] duration-200"
                style={{ width: `${Math.min(100, Math.max(0, job.progress_percent))}%` }}
              />
            </div>
          </CardContent>
        </Card>
      )}

      {/* Sanitized Error / Cancellation / Retry Lineage Banners */}
      {(job.last_error_code || job.last_error_message) && (
        <Alert
          variant="error"
          title={`Last error${job.last_error_code ? ` (${job.last_error_code})` : ""}`}
        >
          <p className="break-words">
            {job.last_error_message ?? "Job encountered an execution error."}
          </p>
        </Alert>
      )}

      {job.cancel_requested_at && (
        <Alert variant="warning" title="Cancellation details">
          <p className="break-words">
            Requested at{" "}
            <time
              dateTime={job.cancel_requested_at}
              title={formatJobTimestampUtc(job.cancel_requested_at)}
            >
              {formatJobTimestampLocal(job.cancel_requested_at)}
            </time>
            {job.cancel_reason ? ` — Reason: ${job.cancel_reason}` : "."}
          </p>
        </Alert>
      )}

      {(job.retried_from_job_id || job.latest_retry_job_id) && (
        <div className="flex flex-wrap items-center gap-3 rounded-xl border border-border bg-surface-secondary/50 px-4 py-3 text-xs">
          {job.retried_from_job_id && (
            <Link
              to={jobDetailPath(job.retried_from_job_id)}
              state={{ from: backTarget }}
              className="inline-flex min-h-[36px] items-center gap-1.5 font-medium text-accent hover:underline"
            >
              <span>Retried from original job ({formatShortJobId(job.retried_from_job_id)})</span>
              <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
            </Link>
          )}
          {job.latest_retry_job_id && (
            <Link
              to={jobDetailPath(job.latest_retry_job_id)}
              state={{ from: backTarget }}
              className="inline-flex min-h-[36px] items-center gap-1.5 font-medium text-accent hover:underline"
            >
              <span>Latest retry job ({formatShortJobId(job.latest_retry_job_id)})</span>
              <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
            </Link>
          )}
        </div>
      )}

      {/* Metadata Summary Grid */}
      <Card>
        <CardHeader className="pb-2">
          <CardTitle>Execution Metadata</CardTitle>
          <CardDescription>
            Timestamps shown in browser local time ({browserTz}) with UTC references.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <dl className="grid grid-cols-1 gap-x-6 gap-y-3 text-xs sm:grid-cols-2 lg:grid-cols-3">
            <div className="space-y-0.5">
              <dt className="text-foreground-muted">Channel</dt>
              <dd className="font-medium text-foreground">
                <Link
                  to={channelDetailPath(job.channel_id)}
                  className="inline-flex items-center gap-1 hover:text-accent hover:underline"
                >
                  <span className="break-words">{job.channel_display_name}</span>
                  <ArrowUpRight className="h-3 w-3 shrink-0" aria-hidden="true" />
                </Link>
              </dd>
            </div>
            <div className="space-y-0.5">
              <dt className="text-foreground-muted">Attempts</dt>
              <dd className="font-medium tabular-nums text-foreground">
                {job.attempt_count} / {job.max_attempts}
              </dd>
            </div>
            <div className="space-y-0.5">
              <dt className="text-foreground-muted">Priority &amp; Version</dt>
              <dd className="font-medium tabular-nums text-foreground">
                Priority {job.priority} · v{job.version}
              </dd>
            </div>
            <div className="space-y-0.5">
              <dt className="text-foreground-muted">Duration / Timeout</dt>
              <dd className="font-medium tabular-nums text-foreground">
                {formatDurationMs(durationMs)} (timeout {job.timeout_seconds}s)
              </dd>
            </div>
            <div className="space-y-0.5">
              <dt className="text-foreground-muted">Created</dt>
              <dd className="font-medium text-foreground">
                <time dateTime={job.created_at} className="whitespace-nowrap">
                  {formatJobTimestampLocal(job.created_at)}
                </time>
                <span className="block text-[11px] font-normal whitespace-nowrap text-foreground-muted">
                  {formatJobTimestampUtc(job.created_at)}
                </span>
              </dd>
            </div>
            <div className="space-y-0.5">
              <dt className="text-foreground-muted">Scheduled For</dt>
              <dd className="font-medium text-foreground">
                <time dateTime={job.scheduled_for} className="whitespace-nowrap">
                  {formatJobTimestampLocal(job.scheduled_for)}
                </time>
                <span className="block text-[11px] font-normal whitespace-nowrap text-foreground-muted">
                  {formatJobTimestampUtc(job.scheduled_for)}
                </span>
              </dd>
            </div>
            <div className="space-y-0.5">
              <dt className="text-foreground-muted">Started</dt>
              <dd className="font-medium text-foreground">
                {job.started_at ? (
                  <>
                    <time dateTime={job.started_at} className="whitespace-nowrap">
                      {formatJobTimestampLocal(job.started_at)}
                    </time>
                    <span className="block text-[11px] font-normal whitespace-nowrap text-foreground-muted">
                      {formatJobTimestampUtc(job.started_at)}
                    </span>
                  </>
                ) : (
                  "—"
                )}
              </dd>
            </div>
            <div className="space-y-0.5">
              <dt className="text-foreground-muted">Completed</dt>
              <dd className="font-medium text-foreground">
                {job.completed_at ? (
                  <>
                    <time dateTime={job.completed_at} className="whitespace-nowrap">
                      {formatJobTimestampLocal(job.completed_at)}
                    </time>
                    <span className="block text-[11px] font-normal whitespace-nowrap text-foreground-muted">
                      {formatJobTimestampUtc(job.completed_at)}
                    </span>
                  </>
                ) : (
                  "—"
                )}
              </dd>
            </div>
            <div className="space-y-0.5">
              <dt className="text-foreground-muted">Execution Deadline</dt>
              <dd className="font-medium text-foreground">
                {job.execution_deadline_at ? (
                  <>
                    <time dateTime={job.execution_deadline_at} className="whitespace-nowrap">
                      {formatJobTimestampLocal(job.execution_deadline_at)}
                    </time>
                    <span className="block text-[11px] font-normal whitespace-nowrap text-foreground-muted">
                      {formatJobTimestampUtc(job.execution_deadline_at)}
                    </span>
                  </>
                ) : (
                  "—"
                )}
              </dd>
            </div>
            <div className="space-y-0.5">
              <dt className="text-foreground-muted">Last Updated</dt>
              <dd className="font-medium text-foreground">
                <time dateTime={job.updated_at} className="whitespace-nowrap">
                  {formatJobTimestampLocal(job.updated_at)}
                </time>
              </dd>
            </div>
            <div className="space-y-0.5">
              <dt className="text-foreground-muted">Last Heartbeat</dt>
              <dd className="font-medium text-foreground">
                {job.last_heartbeat_at ? (
                  <time dateTime={job.last_heartbeat_at} className="whitespace-nowrap">
                    {formatJobTimestampLocal(job.last_heartbeat_at)}
                  </time>
                ) : (
                  "—"
                )}
              </dd>
            </div>
          </dl>
        </CardContent>
      </Card>

      {/* Ordered Execution Attempt Timeline */}
      <Card>
        <CardHeader className="pb-2">
          <div className="flex items-center justify-between gap-2">
            <CardTitle>Execution Attempt History</CardTitle>
            <History className="h-4 w-4 text-accent" aria-hidden="true" />
          </div>
          <CardDescription>
            Ordered execution attempts ({job.attempts.length} recorded).
          </CardDescription>
        </CardHeader>
        <CardContent>
          {job.attempts.length === 0 ? (
            <p className="rounded-xl border border-border bg-surface-secondary/50 px-4 py-3 text-xs text-foreground-muted">
              No worker has claimed this job yet. Attempts will appear here once execution starts.
            </p>
          ) : (
            <ol className="space-y-3">
              {job.attempts.map((attempt) => {
                const attemptMeta = JOB_ATTEMPT_STATUS_META[attempt.status];
                return (
                  <li
                    key={attempt.id}
                    className="space-y-2 rounded-xl border border-border bg-surface-secondary/40 p-3.5 text-xs"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-display font-semibold text-foreground">
                          Attempt #{attempt.attempt_number}
                        </span>
                        <Badge variant={attemptMeta.variant}>{attemptMeta.label}</Badge>
                        {attempt.retryable !== null && (
                          <Badge variant="outline">
                            {attempt.retryable ? "Retryable" : "Non-retryable"}
                          </Badge>
                        )}
                      </div>
                      <span className="tabular-nums text-foreground-muted">
                        Duration: {formatDurationMs(attempt.duration_ms)}
                      </span>
                    </div>

                    <div className="grid grid-cols-1 gap-2 text-[11px] text-foreground-muted sm:grid-cols-3">
                      <div>
                        <span className="block text-foreground-muted">Worker</span>
                        <span className="break-words font-medium text-foreground">
                          {attempt.worker_name}
                        </span>
                      </div>
                      <div>
                        <span className="block text-foreground-muted">Started ({browserTz})</span>
                        <time
                          dateTime={attempt.started_at}
                          title={formatJobTimestampUtc(attempt.started_at)}
                          className="font-medium whitespace-nowrap text-foreground"
                        >
                          {formatJobTimestampLocal(attempt.started_at)}
                        </time>
                      </div>
                      <div>
                        <span className="block text-foreground-muted">Finished</span>
                        {attempt.finished_at ? (
                          <time
                            dateTime={attempt.finished_at}
                            title={formatJobTimestampUtc(attempt.finished_at)}
                            className="font-medium whitespace-nowrap text-foreground"
                          >
                            {formatJobTimestampLocal(attempt.finished_at)}
                          </time>
                        ) : (
                          <span className="font-medium text-foreground">In progress</span>
                        )}
                      </div>
                    </div>

                    {(attempt.error_code || attempt.error_message) && (
                      <div className="rounded-lg border border-[var(--vf-error-border)] bg-[var(--vf-error-bg)] px-3 py-2 text-xs text-[var(--vf-error-fg)]">
                        {attempt.error_code && (
                          <span className="mr-1.5 font-mono font-semibold">
                            [{attempt.error_code}]
                          </span>
                        )}
                        <span className="break-words">
                          {attempt.error_message ?? "Attempt failed."}
                        </span>
                      </div>
                    )}
                  </li>
                );
              })}
            </ol>
          )}
        </CardContent>
      </Card>

      {/* Collapsible Sanitized Input & Result JSON Viewers (Pure Text — Zero dangerouslySetInnerHTML) */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <CollapsibleJsonPanel
          title="Input Payload"
          value={job.input_payload}
          emptyLabel="No input payload"
        />
        <CollapsibleJsonPanel
          title="Result Payload"
          value={job.result_payload}
          emptyLabel="No result payload recorded"
        />
      </div>

      <CancelJobDialog
        job={cancelDialogOpen ? job : null}
        api={jobsApi}
        onClose={() => setCancelDialogOpen(false)}
        onSuccess={handleCancelSuccess}
        onRefreshJob={async () => {
          await detailQuery.refetch();
        }}
      />

      <RetryJobDialog
        job={retryDialogOpen ? job : null}
        isChannelArchived={isChannelArchived}
        mockCapability={mockCapability}
        api={jobsApi}
        onClose={() => setRetryDialogOpen(false)}
        onSuccess={handleRetrySuccess}
        onRefreshJob={async () => {
          await handleManualRefresh();
        }}
      />
    </PageContainer>
  );
}
