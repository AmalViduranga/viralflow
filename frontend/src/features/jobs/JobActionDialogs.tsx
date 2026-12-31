import { ArrowUpRight } from "lucide-react";
import { useId, useRef, useState } from "react";
import { Link } from "react-router";

import { jobDetailPath } from "@/app/routes";
import { Alert, Badge, ConfirmDialog } from "@/components/ui";
import {
  createRetryIdempotencyKey,
  evaluateJobRetryEligibility,
  formatJobApiError,
  formatJobTypeLabel,
  formatShortJobId,
  isJobCancellable,
  JOB_STATUS_META,
  type MockCapabilityState,
} from "@/features/jobs/jobFormatters";
import { useCancelJobMutation, useRetryJobMutation } from "@/features/jobs/useJobs";
import { useSensitivePwaLock } from "@/hooks/usePwa";
import { isApiError } from "@/services/apiError";
import type { JobsApiClient } from "@/services/jobsApi";
import type { JobSubmissionResponse, JobSummary } from "@/types/jobs";

export interface CancelJobDialogProps {
  readonly job: JobSummary | null;
  readonly api?: JobsApiClient;
  readonly onClose: () => void;
  readonly onSuccess: (updated: JobSummary) => void;
  readonly onRefreshJob: (jobId: string) => Promise<void>;
}

function CancelJobDialogContent({
  job,
  api,
  onClose,
  onSuccess,
  onRefreshJob,
}: Omit<CancelJobDialogProps, "job"> & { readonly job: JobSummary }) {
  const reasonId = useId();
  const [reason, setReason] = useState("");
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [versionRefreshed, setVersionRefreshed] = useState(false);

  const cancelMutation = useCancelJobMutation(api);
  const isRunning = job.status === "running";
  const isEligible = isJobCancellable(job.status);

  async function handleConfirm() {
    if (cancelMutation.isPending || !isEligible) {
      return;
    }
    setErrorMessage(null);
    setVersionRefreshed(false);

    try {
      const updated = await cancelMutation.mutateAsync({
        jobId: job.id,
        version: job.version,
        reason: reason.trim() || undefined,
      });
      onSuccess(updated);
      onClose();
    } catch (error) {
      if (isApiError(error) && error.code === "version_conflict") {
        setVersionRefreshed(true);
        await onRefreshJob(job.id);
      }
      setErrorMessage(formatJobApiError(error, "Unable to cancel this job."));
    }
  }

  const statusMeta = JOB_STATUS_META[job.status];

  return (
    <ConfirmDialog
      open
      title={isRunning ? "Request job cancellation?" : "Cancel background job?"}
      description={
        isRunning
          ? "This job is currently executing. Confirming sends a cooperative stop request so the worker stops safely on its next checkpoint."
          : "This job has not started executing yet and will be cancelled immediately. Existing attempt history is preserved."
      }
      confirmLabel={
        cancelMutation.isPending
          ? isRunning
            ? "Requesting…"
            : "Cancelling…"
          : !isEligible
            ? "Unavailable"
            : isRunning
              ? "Request Cancellation"
              : "Cancel Job"
      }
      variant="danger"
      isBusy={cancelMutation.isPending}
      confirmDisabled={!isEligible}
      onCancel={() => {
        if (!cancelMutation.isPending) {
          onClose();
        }
      }}
      onConfirm={() => {
        void handleConfirm();
      }}
    >
      <div className="space-y-3">
        <div className="rounded-xl border border-border bg-surface-secondary/60 p-3 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-semibold text-foreground">
              {formatJobTypeLabel(job.job_type)}
            </span>
            <Badge variant={statusMeta.variant}>{statusMeta.label}</Badge>
          </div>
          <p className="mt-1 break-all font-mono text-[11px] text-foreground-muted">
            {job.channel_display_name} · {formatShortJobId(job.id)} · v{job.version}
          </p>
        </div>

        {!isEligible && (
          <Alert variant="warning" title="Job can no longer be cancelled">
            This job is now in <strong>{statusMeta.label}</strong> status. Close this dialog to
            inspect the latest state.
          </Alert>
        )}

        {errorMessage && (
          <Alert
            variant={versionRefreshed ? "warning" : "error"}
            title={versionRefreshed ? "Job updated concurrently" : "Cancellation failed"}
          >
            {errorMessage}
          </Alert>
        )}

        {isEligible && (
          <div className="space-y-1.5">
            <div className="flex items-center justify-between gap-2">
              <label htmlFor={reasonId} className="text-xs font-medium text-foreground">
                Reason <span className="text-foreground-muted">(optional)</span>
              </label>
              <span className="text-[11px] tabular-nums text-foreground-muted">
                {reason.length}/200
              </span>
            </div>
            <textarea
              id={reasonId}
              rows={2}
              maxLength={200}
              disabled={cancelMutation.isPending}
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              placeholder="Optional operator note (recorded in audit log)"
              className="w-full resize-none rounded-lg border border-border bg-background px-3 py-2 text-xs text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-60"
            />
          </div>
        )}
      </div>
    </ConfirmDialog>
  );
}

/**
 * Confirmation modal for cancelling queued, retry_scheduled, or running jobs.
 * Distinguishes immediate cancellation from cooperative cancel_requested and
 * recovers cleanly from 409 optimistic version conflicts.
 */
export function CancelJobDialog({
  job,
  api,
  onClose,
  onSuccess,
  onRefreshJob,
}: CancelJobDialogProps) {
  useSensitivePwaLock(job !== null);

  if (!job) {
    return null;
  }

  return (
    <CancelJobDialogContent
      key={job.id}
      job={job}
      api={api}
      onClose={onClose}
      onSuccess={onSuccess}
      onRefreshJob={onRefreshJob}
    />
  );
}

export interface RetryJobDialogProps {
  readonly job: JobSummary | null;
  readonly isChannelArchived?: boolean;
  readonly mockCapability?: MockCapabilityState;
  readonly api?: JobsApiClient;
  readonly onClose: () => void;
  readonly onSuccess: (result: JobSubmissionResponse) => void;
  readonly onRefreshJob: (jobId: string) => Promise<void>;
}

function RetryJobDialogContent({
  job,
  isChannelArchived = false,
  mockCapability = "unavailable",
  api,
  onClose,
  onSuccess,
  onRefreshJob,
}: Omit<RetryJobDialogProps, "job"> & { readonly job: JobSummary }) {
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [existingRetryJobId, setExistingRetryJobId] = useState<string | null>(null);
  const [versionRefreshed, setVersionRefreshed] = useState(false);

  // Scoped idempotency key for this confirmed retry dialog session.
  const idempotencyKeyRef = useRef<{ scope: string; key: string } | null>(null);

  const retryMutation = useRetryJobMutation(api);
  const eligibility = evaluateJobRetryEligibility(job, {
    mockCapability,
    isChannelArchived,
  });
  const isEligible = eligibility.allowed;

  async function handleConfirm() {
    const currentEligibility = evaluateJobRetryEligibility(job, {
      mockCapability,
      isChannelArchived,
    });
    if (retryMutation.isPending || !currentEligibility.allowed) {
      return;
    }
    setErrorMessage(null);
    setExistingRetryJobId(null);
    setVersionRefreshed(false);

    const scope = `${job.id}:v${job.version}`;
    if (!idempotencyKeyRef.current || idempotencyKeyRef.current.scope !== scope) {
      idempotencyKeyRef.current = {
        scope,
        key: createRetryIdempotencyKey(job.id, job.version),
      };
    }

    try {
      const result = await retryMutation.mutateAsync({
        jobId: job.id,
        version: job.version,
        idempotencyKey: idempotencyKeyRef.current.key,
      });
      onSuccess(result);
      onClose();
    } catch (error) {
      if (isApiError(error)) {
        if (error.code === "version_conflict") {
          setVersionRefreshed(true);
          await onRefreshJob(job.id);
        }
        if (error.code === "active_retry_already_exists" && error.existingRetryJobId) {
          setExistingRetryJobId(error.existingRetryJobId);
        }
        if (error.code === "job_idempotency_conflict") {
          idempotencyKeyRef.current = null;
        }
      }
      setErrorMessage(formatJobApiError(error, "Unable to retry this job."));
    }
  }

  const statusMeta = JOB_STATUS_META[job.status];

  return (
    <ConfirmDialog
      open
      title="Retry background job?"
      description="Creates a new queued job linked to this job. The original job and its attempt history remain unchanged for auditing."
      confirmLabel={
        retryMutation.isPending
          ? "Creating retry…"
          : !isEligible
            ? "Unavailable"
            : "Create Retry Job"
      }
      variant="default"
      isBusy={retryMutation.isPending}
      confirmDisabled={!isEligible}
      onCancel={() => {
        if (!retryMutation.isPending) {
          onClose();
        }
      }}
      onConfirm={() => {
        void handleConfirm();
      }}
    >
      <div className="space-y-3">
        <div className="rounded-xl border border-border bg-surface-secondary/60 p-3 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-semibold text-foreground">
              {formatJobTypeLabel(job.job_type)}
            </span>
            <Badge variant={statusMeta.variant}>{statusMeta.label}</Badge>
          </div>
          <p className="mt-1 break-all font-mono text-[11px] text-foreground-muted">
            {job.channel_display_name} · {formatShortJobId(job.id)} · v{job.version}
          </p>
        </div>

        {eligibility.reason === "channel_archived" && (
          <Alert variant="warning" title="Channel archived">
            Archived channels cannot accept retried jobs. Reactivate and resume the channel first.
          </Alert>
        )}

        {eligibility.reason === "not_retryable_status" && (
          <Alert variant="warning" title="Job is not eligible for retry">
            Only terminal Failed or Cancelled jobs can be retried. Current status:{" "}
            <strong>{statusMeta.label}</strong>.
          </Alert>
        )}

        {eligibility.reason === "mock_disabled" && (
          <Alert variant="warning" title="Simulated mock retries disabled">
            {eligibility.message}
          </Alert>
        )}

        {eligibility.reason === "mock_capability_unavailable" && (
          <Alert variant="warning" title="Mock capability unavailable">
            {eligibility.message}
          </Alert>
        )}

        {errorMessage && (
          <Alert
            variant={versionRefreshed || existingRetryJobId ? "warning" : "error"}
            title={
              existingRetryJobId
                ? "Active retry already exists"
                : versionRefreshed
                  ? "Job updated concurrently"
                  : "Retry failed"
            }
          >
            <div className="space-y-2">
              <p>{errorMessage}</p>
              {existingRetryJobId && (
                <Link
                  to={jobDetailPath(existingRetryJobId)}
                  onClick={onClose}
                  className="inline-flex min-h-[36px] items-center gap-1.5 font-medium underline underline-offset-4 hover:opacity-90"
                >
                  <span>Open active retry job ({formatShortJobId(existingRetryJobId)})</span>
                  <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
                </Link>
              )}
            </div>
          </Alert>
        )}
      </div>
    </ConfirmDialog>
  );
}

/**
 * Confirmation modal for idempotently retrying a terminal failed or cancelled job.
 * Generates one scoped idempotency key per confirmed dialog session so safely
 * re-submitting after an ambiguous network failure replays the same logical retry.
 */
export function RetryJobDialog({
  job,
  isChannelArchived = false,
  mockCapability = "unavailable",
  api,
  onClose,
  onSuccess,
  onRefreshJob,
}: RetryJobDialogProps) {
  useSensitivePwaLock(job !== null);

  if (!job) {
    return null;
  }

  return (
    <RetryJobDialogContent
      key={job.id}
      job={job}
      isChannelArchived={isChannelArchived}
      mockCapability={mockCapability}
      api={api}
      onClose={onClose}
      onSuccess={onSuccess}
      onRefreshJob={onRefreshJob}
    />
  );
}
