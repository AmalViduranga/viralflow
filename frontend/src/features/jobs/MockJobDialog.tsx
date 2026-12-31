import { FlaskConical, Loader2, ShieldAlert, X } from "lucide-react";
import { type FormEvent, useEffect, useId, useMemo, useRef, useState } from "react";
import { Link } from "react-router";

import { ROUTES } from "@/app/routes";
import { Alert, Badge, Button, Input } from "@/components/ui";
import {
  createMockJobIdempotencyKey,
  formatJobApiError,
  MOCK_PIPELINE_SCENARIO_OPTIONS,
} from "@/features/jobs/jobFormatters";
import { useEnqueueMockJobMutation } from "@/features/jobs/useJobs";
import { useActiveChannel } from "@/hooks/useActiveChannel";
import { useSensitivePwaLock } from "@/hooks/usePwa";
import { isApiError } from "@/services/apiError";
import type { JobsApiClient } from "@/services/jobsApi";
import type {
  EnqueueMockJobRequest,
  JobSubmissionResponse,
  MockJobType,
  MockPipelineScenario,
} from "@/types/jobs";

export interface MockJobDialogProps {
  readonly open: boolean;
  readonly mockJobsEnabled: boolean;
  readonly isOnline: boolean;
  readonly api?: JobsApiClient;
  readonly onClose: () => void;
  readonly onSuccess: (result: JobSubmissionResponse) => void;
}

// eslint-disable-next-line no-control-regex -- intentionally detects ASCII control characters
const CONTROL_CHAR_PATTERN = /[\u0000-\u001F\u007F]/;

function MockJobDialogContent({
  mockJobsEnabled,
  isOnline,
  api,
  onClose,
  onSuccess,
}: Omit<MockJobDialogProps, "open">) {
  const { selectedChannelId, selectedChannel, channels } = useActiveChannel();
  const enqueueMutation = useEnqueueMockJobMutation(api);

  const eligibleChannels = useMemo(
    () => channels.filter((ch) => ch.status !== "archived"),
    [channels],
  );
  const activeChannels = useMemo(
    () => eligibleChannels.filter((ch) => ch.status === "active"),
    [eligibleChannels],
  );

  // If a specific non-archived channel is selected globally, use it; if "All Channels" is
  // selected, pre-select the first active channel when unambiguous, else require explicit pick.
  const initialChannelId = useMemo(() => {
    if (selectedChannelId && selectedChannel && selectedChannel.status !== "archived") {
      return selectedChannelId;
    }
    if (activeChannels.length === 1) {
      return activeChannels[0]?.id ?? "";
    }
    return "";
  }, [activeChannels, selectedChannel, selectedChannelId]);

  const [channelId, setChannelId] = useState<string>(initialChannelId);
  const [jobType, setJobType] = useState<MockJobType>("mock_pipeline_simulation");
  const [scenario, setScenario] = useState<MockPipelineScenario>("succeed");
  const [stepDelayInput, setStepDelayInput] = useState<string>("200");
  const [maxAttemptsInput, setMaxAttemptsInput] = useState<string>("3");
  const [timeoutSecondsInput, setTimeoutSecondsInput] = useState<string>("60");
  const [label, setLabel] = useState<string>("");
  const [validationError, setValidationError] = useState<string | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);

  // Stable idempotency key per canonical submission signature so retrying after an
  // ambiguous network failure safely replays the same logical job without duplicates.
  const idempotencyRef = useRef<{ signature: string; key: string } | null>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);

  const titleId = useId();
  const descriptionId = useId();
  const channelSelectId = useId();
  const jobTypeSelectId = useId();
  const scenarioSelectId = useId();
  const stepDelayId = useId();
  const labelInputId = useId();
  const maxAttemptsId = useId();
  const timeoutSecondsId = useId();

  useEffect(() => {
    previousFocusRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closeButtonRef.current?.focus();

    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape" && !enqueueMutation.isPending) {
        event.preventDefault();
        onClose();
      }
    }

    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("keydown", handleKeyDown);
      previousFocusRef.current?.focus();
    };
  }, [enqueueMutation.isPending, onClose]);

  const selectedTargetChannel = useMemo(
    () => eligibleChannels.find((ch) => ch.id === channelId) ?? null,
    [channelId, eligibleChannels],
  );

  const selectedScenarioMeta = useMemo(
    () =>
      MOCK_PIPELINE_SCENARIO_OPTIONS.find((item) => item.value === scenario) ??
      MOCK_PIPELINE_SCENARIO_OPTIONS[0],
    [scenario],
  );

  function handleScenarioChange(nextScenario: MockPipelineScenario) {
    setScenario(nextScenario);
    const meta = MOCK_PIPELINE_SCENARIO_OPTIONS.find((item) => item.value === nextScenario);
    if (meta) {
      setStepDelayInput(String(meta.defaultStepDelayMs));
      setMaxAttemptsInput(String(meta.defaultMaxAttempts));
      setTimeoutSecondsInput(String(meta.defaultTimeoutSeconds));
    }
    setValidationError(null);
    setSubmitError(null);
  }

  function validateForm():
    | { readonly ok: true; readonly request: Omit<EnqueueMockJobRequest, "idempotency_key"> }
    | { readonly ok: false; readonly message: string } {
    if (!mockJobsEnabled) {
      return { ok: false, message: "Mock jobs are disabled in this environment." };
    }
    if (!isOnline) {
      return { ok: false, message: "Reconnect to the network before submitting a mock job." };
    }
    if (!channelId.trim()) {
      return { ok: false, message: "Select a channel before submitting a mock job." };
    }

    const trimmedLabel = label.trim();
    if (label.length > 0 && trimmedLabel.length === 0) {
      return { ok: false, message: "Label cannot consist only of whitespace." };
    }
    if (trimmedLabel.length > 80) {
      return { ok: false, message: "Label must be 80 characters or fewer." };
    }
    if (CONTROL_CHAR_PATTERN.test(trimmedLabel)) {
      return { ok: false, message: "Label must not contain control characters." };
    }

    const parsedAttempts = Number(maxAttemptsInput);
    if (
      maxAttemptsInput.trim() === "" ||
      !Number.isInteger(parsedAttempts) ||
      parsedAttempts < 1 ||
      parsedAttempts > 5
    ) {
      return { ok: false, message: "Max attempts must be a whole number between 1 and 5." };
    }

    const parsedTimeout = Number(timeoutSecondsInput);
    if (
      timeoutSecondsInput.trim() === "" ||
      !Number.isInteger(parsedTimeout) ||
      parsedTimeout < 5 ||
      parsedTimeout > 300
    ) {
      return {
        ok: false,
        message: "Timeout must be a whole number between 5 and 300 seconds.",
      };
    }

    if (jobType === "mock_noop") {
      return {
        ok: true,
        request: {
          channel_id: channelId,
          job_type: "mock_noop",
          max_attempts: parsedAttempts,
          timeout_seconds: parsedTimeout,
          input_payload: trimmedLabel ? { label: trimmedLabel } : {},
        },
      };
    }

    const parsedDelay = Number(stepDelayInput);
    if (
      stepDelayInput.trim() === "" ||
      !Number.isInteger(parsedDelay) ||
      parsedDelay < 0 ||
      parsedDelay > 2000
    ) {
      return {
        ok: false,
        message: "Step delay must be a whole number between 0 and 2000 ms.",
      };
    }

    return {
      ok: true,
      request: {
        channel_id: channelId,
        job_type: "mock_pipeline_simulation",
        max_attempts: parsedAttempts,
        timeout_seconds: parsedTimeout,
        input_payload: {
          scenario,
          step_delay_ms: parsedDelay,
          ...(trimmedLabel ? { label: trimmedLabel } : {}),
        },
      },
    };
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (enqueueMutation.isPending) {
      return;
    }

    setValidationError(null);
    setSubmitError(null);

    const validated = validateForm();
    if (!validated.ok) {
      setValidationError(validated.message);
      return;
    }

    const signature = JSON.stringify(validated.request);
    if (!idempotencyRef.current || idempotencyRef.current.signature !== signature) {
      idempotencyRef.current = {
        signature,
        key: createMockJobIdempotencyKey(validated.request.channel_id, validated.request.job_type),
      };
    }

    try {
      const result = await enqueueMutation.mutateAsync({
        ...validated.request,
        idempotency_key: idempotencyRef.current.key,
      });
      onSuccess(result);
      onClose();
    } catch (error) {
      if (isApiError(error) && error.code === "job_idempotency_conflict") {
        idempotencyRef.current = null;
      }
      setSubmitError(formatJobApiError(error, "Unable to enqueue simulated mock job."));
    }
  }

  const canSubmit =
    mockJobsEnabled && isOnline && eligibleChannels.length > 0 && !enqueueMutation.isPending;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-4">
      <div
        className="fixed inset-0 bg-black/65 backdrop-blur-[2px]"
        aria-hidden="true"
        onClick={() => {
          if (!enqueueMutation.isPending) {
            onClose();
          }
        }}
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={descriptionId}
        className="relative z-10 flex max-h-[90vh] w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-border bg-card shadow-[var(--vf-shadow-card)]"
      >
        {/* Header */}
        <div className="flex items-start justify-between gap-3 border-b border-border px-5 py-4">
          <div className="flex items-start gap-3">
            <span className="inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-accent-surface text-accent">
              <FlaskConical className="h-5 w-5" aria-hidden="true" />
            </span>
            <div className="min-w-0 space-y-1">
              <div className="flex flex-wrap items-center gap-2">
                <h2
                  id={titleId}
                  className="font-display text-lg font-semibold tracking-tight text-foreground"
                >
                  Run Mock Job
                </h2>
                <Badge variant="warning">Dev Only</Badge>
              </div>
              <p id={descriptionId} className="text-xs leading-relaxed text-foreground-secondary">
                Simulated test job — no AI generation or publishing.
              </p>
            </div>
          </div>
          <Button
            ref={closeButtonRef}
            type="button"
            variant="ghost"
            size="icon"
            disabled={enqueueMutation.isPending}
            aria-label="Close Run Mock Job dialog"
            onClick={onClose}
            className="h-9 w-9 shrink-0"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </Button>
        </div>

        {/* Form body */}
        <form
          onSubmit={(event) => void handleSubmit(event)}
          noValidate
          className="flex min-h-0 flex-1 flex-col"
        >
          <div className="space-y-4 overflow-y-auto px-5 py-4">
            <div className="flex items-start gap-2.5 rounded-xl border border-[var(--vf-info-border)] bg-[var(--vf-info-bg)] px-3.5 py-2.5 text-xs text-[var(--vf-info-fg)]">
              <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
              <span>
                <strong>Simulated test job — no AI generation or publishing.</strong> Exercises the
                real PostgreSQL job queue and AI worker subprocess pipeline with zero external API
                or quota usage.
              </span>
            </div>

            {!mockJobsEnabled && (
              <Alert variant="warning" title="Mock jobs unavailable">
                Mock job submission is disabled by backend configuration.
              </Alert>
            )}

            {eligibleChannels.length === 0 && (
              <Alert variant="warning" title="No eligible channels">
                <div className="space-y-2">
                  <p>
                    Create or activate a channel first before running a simulated background job.
                  </p>
                  <Link
                    to={ROUTES.CHANNELS}
                    onClick={onClose}
                    className="inline-flex font-semibold underline underline-offset-4"
                  >
                    Go to Channels
                  </Link>
                </div>
              </Alert>
            )}

            {validationError && (
              <Alert variant="error" title="Check mock job inputs">
                {validationError}
              </Alert>
            )}

            {submitError && (
              <Alert variant="error" title="Unable to enqueue mock job">
                {submitError}
              </Alert>
            )}

            {/* Channel selection */}
            <div className="space-y-1.5">
              <label
                htmlFor={channelSelectId}
                className="block text-xs font-medium text-foreground"
              >
                Target Channel
              </label>
              <select
                id={channelSelectId}
                value={channelId}
                disabled={enqueueMutation.isPending || eligibleChannels.length === 0}
                onChange={(event) => {
                  setChannelId(event.target.value);
                  setValidationError(null);
                  setSubmitError(null);
                }}
                className="min-h-[44px] w-full rounded-lg border border-border bg-background px-3 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-60 sm:min-h-[38px]"
              >
                <option value="">Select a channel…</option>
                {eligibleChannels.map((ch) => (
                  <option key={ch.id} value={ch.id}>
                    {ch.display_name} ({ch.status})
                  </option>
                ))}
              </select>
              {selectedTargetChannel && selectedTargetChannel.status !== "active" && (
                <p className="text-[11px] text-[var(--vf-warning-fg)]">
                  This channel is currently <strong>{selectedTargetChannel.status}</strong>. The job
                  will queue safely, but workers only claim jobs for active channels.
                </p>
              )}
            </div>

            {/* Job type selection */}
            <div className="space-y-1.5">
              <label
                htmlFor={jobTypeSelectId}
                className="block text-xs font-medium text-foreground"
              >
                Mock Job Type
              </label>
              <select
                id={jobTypeSelectId}
                value={jobType}
                disabled={enqueueMutation.isPending}
                onChange={(event) => {
                  const nextType = event.target.value as MockJobType;
                  setJobType(nextType);
                  if (nextType === "mock_noop") {
                    setMaxAttemptsInput("3");
                    setTimeoutSecondsInput("60");
                  } else {
                    const meta = MOCK_PIPELINE_SCENARIO_OPTIONS.find(
                      (item) => item.value === scenario,
                    );
                    if (meta) {
                      setStepDelayInput(String(meta.defaultStepDelayMs));
                      setMaxAttemptsInput(String(meta.defaultMaxAttempts));
                      setTimeoutSecondsInput(String(meta.defaultTimeoutSeconds));
                    }
                  }
                  setValidationError(null);
                  setSubmitError(null);
                }}
                className="min-h-[44px] w-full rounded-lg border border-border bg-background px-3 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-60 sm:min-h-[38px]"
              >
                <option value="mock_pipeline_simulation">
                  Mock Pipeline Simulation (mock_pipeline_simulation)
                </option>
                <option value="mock_noop">Mock No-Op (mock_noop)</option>
              </select>
            </div>

            {/* Scenario & delay controls for mock_pipeline_simulation */}
            {jobType === "mock_pipeline_simulation" && (
              <>
                <div className="space-y-1.5">
                  <label
                    htmlFor={scenarioSelectId}
                    className="block text-xs font-medium text-foreground"
                  >
                    Simulation Scenario
                  </label>
                  <select
                    id={scenarioSelectId}
                    value={scenario}
                    disabled={enqueueMutation.isPending}
                    onChange={(event) =>
                      handleScenarioChange(event.target.value as MockPipelineScenario)
                    }
                    className="min-h-[44px] w-full rounded-lg border border-border bg-background px-3 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-60 sm:min-h-[38px]"
                  >
                    {MOCK_PIPELINE_SCENARIO_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                  {selectedScenarioMeta && (
                    <p className="text-[11px] leading-relaxed text-foreground-secondary">
                      {selectedScenarioMeta.description}
                    </p>
                  )}
                </div>

                <div className="space-y-1.5">
                  <div className="flex items-center justify-between gap-2">
                    <label htmlFor={stepDelayId} className="text-xs font-medium text-foreground">
                      Step Delay (ms)
                    </label>
                    <span className="text-[11px] text-foreground-muted">0 – 2000 ms</span>
                  </div>
                  <Input
                    id={stepDelayId}
                    type="number"
                    inputMode="numeric"
                    min={0}
                    max={2000}
                    step={50}
                    disabled={enqueueMutation.isPending}
                    value={stepDelayInput}
                    onChange={(event) => {
                      setStepDelayInput(event.target.value);
                      setValidationError(null);
                    }}
                    className="min-h-[44px] sm:min-h-[38px]"
                  />
                </div>
              </>
            )}

            {/* Optional label */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label htmlFor={labelInputId} className="text-xs font-medium text-foreground">
                  Label <span className="text-foreground-muted">(optional)</span>
                </label>
                <span className="text-[11px] tabular-nums text-foreground-muted">
                  {label.trim().length}/80
                </span>
              </div>
              <Input
                id={labelInputId}
                type="text"
                maxLength={80}
                disabled={enqueueMutation.isPending}
                value={label}
                onChange={(event) => {
                  setLabel(event.target.value);
                  setValidationError(null);
                }}
                placeholder="e.g. smoke-test-run"
                className="min-h-[44px] sm:min-h-[38px]"
              />
            </div>

            {/* Bounded execution limits */}
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div className="space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <label htmlFor={maxAttemptsId} className="text-xs font-medium text-foreground">
                    Max Attempts
                  </label>
                  <span className="text-[11px] text-foreground-muted">1 – 5</span>
                </div>
                <Input
                  id={maxAttemptsId}
                  type="number"
                  inputMode="numeric"
                  min={1}
                  max={5}
                  disabled={enqueueMutation.isPending}
                  value={maxAttemptsInput}
                  onChange={(event) => {
                    setMaxAttemptsInput(event.target.value);
                    setValidationError(null);
                  }}
                  className="min-h-[44px] sm:min-h-[38px]"
                />
              </div>

              <div className="space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <label htmlFor={timeoutSecondsId} className="text-xs font-medium text-foreground">
                    Timeout (s)
                  </label>
                  <span className="text-[11px] text-foreground-muted">5 – 300 s</span>
                </div>
                <Input
                  id={timeoutSecondsId}
                  type="number"
                  inputMode="numeric"
                  min={5}
                  max={300}
                  disabled={enqueueMutation.isPending}
                  value={timeoutSecondsInput}
                  onChange={(event) => {
                    setTimeoutSecondsInput(event.target.value);
                    setValidationError(null);
                  }}
                  className="min-h-[44px] sm:min-h-[38px]"
                />
              </div>
            </div>
          </div>

          {/* Footer */}
          <div className="flex flex-col-reverse gap-2 border-t border-border px-5 py-3.5 sm:flex-row sm:justify-end">
            <Button
              type="button"
              variant="secondary"
              disabled={enqueueMutation.isPending}
              onClick={onClose}
              className="min-h-[44px]"
            >
              Cancel
            </Button>
            <Button type="submit" variant="primary" disabled={!canSubmit} className="min-h-[44px]">
              {enqueueMutation.isPending && (
                <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
              )}
              <span>{enqueueMutation.isPending ? "Submitting…" : "Enqueue Mock Job"}</span>
            </Button>
          </div>
        </form>
      </div>
    </div>
  );
}

/**
 * Strictly non-production modal for triggering controlled mock verification jobs
 * (`POST /api/v1/jobs/mock`) with client validation, idempotency key reuse, and
 * PWA update protection.
 */
export function MockJobDialog({
  open,
  mockJobsEnabled,
  isOnline,
  api,
  onClose,
  onSuccess,
}: MockJobDialogProps) {
  useSensitivePwaLock(open);

  if (!open) {
    return null;
  }

  return (
    <MockJobDialogContent
      mockJobsEnabled={mockJobsEnabled}
      isOnline={isOnline}
      api={api}
      onClose={onClose}
      onSuccess={onSuccess}
    />
  );
}
