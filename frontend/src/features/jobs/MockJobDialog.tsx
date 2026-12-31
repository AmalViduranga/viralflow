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
import { cn } from "@/lib/cn";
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

type MockFieldKey = "channelId" | "stepDelay" | "label" | "maxAttempts" | "timeoutSeconds";
type MockFieldErrors = Partial<Record<MockFieldKey, string>>;

// eslint-disable-next-line no-control-regex -- intentionally detects ASCII control characters
const CONTROL_CHAR_PATTERN = /[\u0000-\u001F\u007F]/;

function parseStrictWholeNumber(raw: string): number | null {
  const trimmed = raw.trim();
  if (!/^\d+$/.test(trimmed)) {
    return null;
  }
  const parsed = Number.parseInt(trimmed, 10);
  return Number.isSafeInteger(parsed) ? parsed : null;
}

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
  const [fieldErrors, setFieldErrors] = useState<MockFieldErrors>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);

  // Stable idempotency key per canonical submission signature so retrying after an
  // ambiguous network failure safely replays the same logical job without duplicates.
  const idempotencyRef = useRef<{ signature: string; key: string } | null>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);

  const channelSelectRef = useRef<HTMLSelectElement>(null);
  const stepDelayInputRef = useRef<HTMLInputElement>(null);
  const labelInputRef = useRef<HTMLInputElement>(null);
  const maxAttemptsInputRef = useRef<HTMLInputElement>(null);
  const timeoutSecondsInputRef = useRef<HTMLInputElement>(null);

  const titleId = useId();
  const descriptionId = useId();
  const channelSelectId = useId();
  const channelErrorId = useId();
  const jobTypeSelectId = useId();
  const jobTypeHelpId = useId();
  const scenarioSelectId = useId();
  const scenarioHelpId = useId();
  const stepDelayId = useId();
  const stepDelayErrorId = useId();
  const labelInputId = useId();
  const labelErrorId = useId();
  const maxAttemptsId = useId();
  const maxAttemptsErrorId = useId();
  const timeoutSecondsId = useId();
  const timeoutSecondsErrorId = useId();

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

  function clearFieldError(field: MockFieldKey) {
    setFieldErrors((prev) => {
      if (!prev[field]) {
        return prev;
      }
      const next = { ...prev };
      delete next[field];
      return next;
    });
    setFormError(null);
  }

  function handleScenarioChange(nextScenario: MockPipelineScenario) {
    setScenario(nextScenario);
    const meta = MOCK_PIPELINE_SCENARIO_OPTIONS.find((item) => item.value === nextScenario);
    if (meta) {
      setStepDelayInput(String(meta.defaultStepDelayMs));
      setMaxAttemptsInput(String(meta.defaultMaxAttempts));
      setTimeoutSecondsInput(String(meta.defaultTimeoutSeconds));
    }
    setFieldErrors({});
    setFormError(null);
    setSubmitError(null);
  }

  function focusFirstInvalidField(errors: MockFieldErrors) {
    const orderedRefs: readonly {
      readonly key: MockFieldKey;
      readonly ref: { readonly current: HTMLElement | null };
    }[] = [
      { key: "channelId", ref: channelSelectRef },
      { key: "stepDelay", ref: stepDelayInputRef },
      { key: "label", ref: labelInputRef },
      { key: "maxAttempts", ref: maxAttemptsInputRef },
      { key: "timeoutSeconds", ref: timeoutSecondsInputRef },
    ];
    for (const item of orderedRefs) {
      if (errors[item.key] && item.ref.current) {
        item.ref.current.focus();
        return;
      }
    }
  }

  function validateForm():
    | { readonly ok: true; readonly request: Omit<EnqueueMockJobRequest, "idempotency_key"> }
    | {
        readonly ok: false;
        readonly formError?: string;
        readonly fieldErrors: MockFieldErrors;
      } {
    if (!mockJobsEnabled) {
      return {
        ok: false,
        formError: "Mock jobs are disabled in this environment.",
        fieldErrors: {},
      };
    }
    if (!isOnline) {
      return {
        ok: false,
        formError: "Reconnect to the network before submitting a mock job.",
        fieldErrors: {},
      };
    }

    const errors: MockFieldErrors = {};

    if (!channelId.trim()) {
      errors.channelId = "Select a channel before submitting a mock job.";
    }

    const trimmedLabel = label.trim();
    if (label.length > 0 && trimmedLabel.length === 0) {
      errors.label = "Label cannot consist only of whitespace.";
    } else if (trimmedLabel.length > 80) {
      errors.label = "Label must be 80 characters or fewer.";
    } else if (CONTROL_CHAR_PATTERN.test(trimmedLabel)) {
      errors.label = "Label must not contain control characters.";
    }

    const parsedAttempts = parseStrictWholeNumber(maxAttemptsInput);
    if (parsedAttempts === null || parsedAttempts < 1 || parsedAttempts > 5) {
      errors.maxAttempts = "Max attempts must be a whole number between 1 and 5.";
    }

    const parsedTimeout = parseStrictWholeNumber(timeoutSecondsInput);
    if (parsedTimeout === null || parsedTimeout < 5 || parsedTimeout > 300) {
      errors.timeoutSeconds = "Timeout must be a whole number between 5 and 300 seconds.";
    }

    let parsedDelay: number | null = null;
    if (jobType === "mock_pipeline_simulation") {
      parsedDelay = parseStrictWholeNumber(stepDelayInput);
      if (parsedDelay === null || parsedDelay < 0 || parsedDelay > 2000) {
        errors.stepDelay = "Step delay must be a whole number between 0 and 2000 ms.";
      }
    }

    if (Object.keys(errors).length > 0) {
      return { ok: false, fieldErrors: errors };
    }

    if (jobType === "mock_noop") {
      return {
        ok: true,
        request: {
          channel_id: channelId,
          job_type: "mock_noop",
          max_attempts: parsedAttempts!,
          timeout_seconds: parsedTimeout!,
          input_payload: trimmedLabel ? { label: trimmedLabel } : {},
        },
      };
    }

    return {
      ok: true,
      request: {
        channel_id: channelId,
        job_type: "mock_pipeline_simulation",
        max_attempts: parsedAttempts!,
        timeout_seconds: parsedTimeout!,
        input_payload: {
          scenario,
          step_delay_ms: parsedDelay!,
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

    setFieldErrors({});
    setFormError(null);
    setSubmitError(null);

    const validated = validateForm();
    if (!validated.ok) {
      setFieldErrors(validated.fieldErrors);
      setFormError(validated.formError ?? null);
      focusFirstInvalidField(validated.fieldErrors);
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
    <div className="fixed inset-0 z-50 flex items-center justify-center p-2.5 sm:p-4">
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
        className="relative z-10 flex max-h-[92vh] w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-border bg-card shadow-[var(--vf-shadow-card)]"
      >
        {/* Compact Header */}
        <div className="flex items-center justify-between gap-2.5 border-b border-border px-4 py-3 sm:px-5 sm:py-3.5">
          <div className="flex min-w-0 items-center gap-2.5">
            <span className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-accent-surface text-accent">
              <FlaskConical className="h-4 w-4" aria-hidden="true" />
            </span>
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <h2
                id={titleId}
                className="font-display text-base font-semibold tracking-tight text-foreground sm:text-lg"
              >
                Run Mock Job
              </h2>
              <Badge variant="warning">Dev Only</Badge>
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
          <div className="space-y-3 overflow-y-auto px-4 py-3 sm:space-y-3.5 sm:px-5 sm:py-4">
            {/* Single prominent simulation notice */}
            <div
              id={descriptionId}
              className="flex items-start gap-2 rounded-xl border border-[var(--vf-info-border)] bg-[var(--vf-info-bg)] px-3 py-2 text-xs leading-snug text-[var(--vf-info-fg)]"
            >
              <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
              <span>
                <strong>Simulated test job — no AI generation or publishing.</strong> Exercises the
                PostgreSQL queue and worker subprocess pipeline with zero API usage.
              </span>
            </div>

            {!mockJobsEnabled && (
              <Alert variant="warning" title="Mock jobs unavailable">
                Mock job submission is disabled by backend configuration.
              </Alert>
            )}

            {eligibleChannels.length === 0 && (
              <Alert variant="warning" title="No eligible channels">
                <div className="space-y-1.5">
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

            {formError && (
              <Alert variant="error" title="Cannot submit mock job">
                {formError}
              </Alert>
            )}

            {submitError && (
              <Alert variant="error" title="Unable to enqueue mock job">
                {submitError}
              </Alert>
            )}

            {/* Channel selection */}
            <div className="space-y-1">
              <label
                htmlFor={channelSelectId}
                className="block text-xs font-medium text-foreground"
              >
                Target Channel
              </label>
              <select
                ref={channelSelectRef}
                id={channelSelectId}
                value={channelId}
                disabled={enqueueMutation.isPending || eligibleChannels.length === 0}
                aria-invalid={Boolean(fieldErrors.channelId)}
                aria-describedby={fieldErrors.channelId ? channelErrorId : undefined}
                onChange={(event) => {
                  setChannelId(event.target.value);
                  clearFieldError("channelId");
                  setSubmitError(null);
                }}
                className={cn(
                  "min-h-[42px] w-full rounded-lg border bg-background px-3 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-60 sm:min-h-[38px]",
                  fieldErrors.channelId ? "border-[var(--vf-error-border)]" : "border-border",
                )}
              >
                <option value="">Select a channel…</option>
                {eligibleChannels.map((ch) => (
                  <option key={ch.id} value={ch.id}>
                    {ch.display_name} ({ch.status})
                  </option>
                ))}
              </select>
              {fieldErrors.channelId && (
                <p
                  id={channelErrorId}
                  role="alert"
                  className="text-[11px] font-medium text-[var(--vf-error-fg)]"
                >
                  {fieldErrors.channelId}
                </p>
              )}
              {selectedTargetChannel && selectedTargetChannel.status !== "active" && (
                <p className="text-[11px] text-[var(--vf-warning-fg)]">
                  This channel is currently <strong>{selectedTargetChannel.status}</strong>. The job
                  will queue safely, but workers only claim jobs for active channels.
                </p>
              )}
            </div>

            {/* Job type selection */}
            <div className="space-y-1">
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
                aria-describedby={jobTypeHelpId}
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
                  setFieldErrors({});
                  setFormError(null);
                  setSubmitError(null);
                }}
                className="min-h-[42px] w-full rounded-lg border border-border bg-background px-3 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-60 sm:min-h-[38px]"
              >
                <option value="mock_pipeline_simulation">Mock Pipeline Simulation</option>
                <option value="mock_noop">Mock No-Op</option>
              </select>
              <p id={jobTypeHelpId} className="text-[11px] text-foreground-muted">
                Job type ID:{" "}
                <code className="break-all font-mono text-foreground-secondary">{jobType}</code>
              </p>
            </div>

            {/* Scenario & delay controls for mock_pipeline_simulation */}
            {jobType === "mock_pipeline_simulation" && (
              <>
                <div className="space-y-1">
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
                    aria-describedby={scenarioHelpId}
                    onChange={(event) =>
                      handleScenarioChange(event.target.value as MockPipelineScenario)
                    }
                    className="min-h-[42px] w-full rounded-lg border border-border bg-background px-3 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-60 sm:min-h-[38px]"
                  >
                    {MOCK_PIPELINE_SCENARIO_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                  {selectedScenarioMeta && (
                    <p
                      id={scenarioHelpId}
                      className="text-[11px] leading-snug text-foreground-secondary"
                    >
                      {selectedScenarioMeta.description}
                    </p>
                  )}
                </div>

                <div className="space-y-1">
                  <div className="flex items-center justify-between gap-2">
                    <label htmlFor={stepDelayId} className="text-xs font-medium text-foreground">
                      Step Delay (ms)
                    </label>
                    <span className="text-[11px] text-foreground-muted">0 – 2000 ms</span>
                  </div>
                  <Input
                    ref={stepDelayInputRef}
                    id={stepDelayId}
                    type="number"
                    inputMode="numeric"
                    min={0}
                    max={2000}
                    step={50}
                    disabled={enqueueMutation.isPending}
                    value={stepDelayInput}
                    aria-invalid={Boolean(fieldErrors.stepDelay)}
                    aria-describedby={fieldErrors.stepDelay ? stepDelayErrorId : undefined}
                    onChange={(event) => {
                      setStepDelayInput(event.target.value);
                      clearFieldError("stepDelay");
                    }}
                    className={cn(
                      "min-h-[42px] sm:min-h-[38px]",
                      fieldErrors.stepDelay && "border-[var(--vf-error-border)]",
                    )}
                  />
                  {fieldErrors.stepDelay && (
                    <p
                      id={stepDelayErrorId}
                      role="alert"
                      className="text-[11px] font-medium text-[var(--vf-error-fg)]"
                    >
                      {fieldErrors.stepDelay}
                    </p>
                  )}
                </div>
              </>
            )}

            {/* Optional label */}
            <div className="space-y-1">
              <div className="flex items-center justify-between gap-2">
                <label htmlFor={labelInputId} className="text-xs font-medium text-foreground">
                  Label <span className="text-foreground-muted">(optional)</span>
                </label>
                <span className="text-[11px] tabular-nums text-foreground-muted">
                  {label.trim().length}/80
                </span>
              </div>
              <Input
                ref={labelInputRef}
                id={labelInputId}
                type="text"
                maxLength={80}
                disabled={enqueueMutation.isPending}
                value={label}
                aria-invalid={Boolean(fieldErrors.label)}
                aria-describedby={fieldErrors.label ? labelErrorId : undefined}
                onChange={(event) => {
                  setLabel(event.target.value);
                  clearFieldError("label");
                }}
                placeholder="e.g. smoke-test-run"
                className={cn(
                  "min-h-[42px] sm:min-h-[38px]",
                  fieldErrors.label && "border-[var(--vf-error-border)]",
                )}
              />
              {fieldErrors.label && (
                <p
                  id={labelErrorId}
                  role="alert"
                  className="text-[11px] font-medium text-[var(--vf-error-fg)]"
                >
                  {fieldErrors.label}
                </p>
              )}
            </div>

            {/* Bounded execution limits — compact 2-column layout across mobile and desktop */}
            <div className="grid grid-cols-2 gap-2.5 sm:gap-3">
              <div className="space-y-1">
                <div className="flex flex-wrap items-center justify-between gap-1">
                  <label htmlFor={maxAttemptsId} className="text-xs font-medium text-foreground">
                    Max Attempts
                  </label>
                  <span className="text-[11px] text-foreground-muted">1–5</span>
                </div>
                <Input
                  ref={maxAttemptsInputRef}
                  id={maxAttemptsId}
                  type="number"
                  inputMode="numeric"
                  min={1}
                  max={5}
                  disabled={enqueueMutation.isPending}
                  value={maxAttemptsInput}
                  aria-invalid={Boolean(fieldErrors.maxAttempts)}
                  aria-describedby={fieldErrors.maxAttempts ? maxAttemptsErrorId : undefined}
                  onChange={(event) => {
                    setMaxAttemptsInput(event.target.value);
                    clearFieldError("maxAttempts");
                  }}
                  className={cn(
                    "min-h-[42px] sm:min-h-[38px]",
                    fieldErrors.maxAttempts && "border-[var(--vf-error-border)]",
                  )}
                />
                {fieldErrors.maxAttempts && (
                  <p
                    id={maxAttemptsErrorId}
                    role="alert"
                    className="text-[11px] font-medium text-[var(--vf-error-fg)]"
                  >
                    {fieldErrors.maxAttempts}
                  </p>
                )}
              </div>

              <div className="space-y-1">
                <div className="flex flex-wrap items-center justify-between gap-1">
                  <label htmlFor={timeoutSecondsId} className="text-xs font-medium text-foreground">
                    Timeout (s)
                  </label>
                  <span className="text-[11px] text-foreground-muted">5–300 s</span>
                </div>
                <Input
                  ref={timeoutSecondsInputRef}
                  id={timeoutSecondsId}
                  type="number"
                  inputMode="numeric"
                  min={5}
                  max={300}
                  disabled={enqueueMutation.isPending}
                  value={timeoutSecondsInput}
                  aria-invalid={Boolean(fieldErrors.timeoutSeconds)}
                  aria-describedby={fieldErrors.timeoutSeconds ? timeoutSecondsErrorId : undefined}
                  onChange={(event) => {
                    setTimeoutSecondsInput(event.target.value);
                    clearFieldError("timeoutSeconds");
                  }}
                  className={cn(
                    "min-h-[42px] sm:min-h-[38px]",
                    fieldErrors.timeoutSeconds && "border-[var(--vf-error-border)]",
                  )}
                />
                {fieldErrors.timeoutSeconds && (
                  <p
                    id={timeoutSecondsErrorId}
                    role="alert"
                    className="text-[11px] font-medium text-[var(--vf-error-fg)]"
                  >
                    {fieldErrors.timeoutSeconds}
                  </p>
                )}
              </div>
            </div>
          </div>

          {/* Footer */}
          <div className="flex flex-col-reverse gap-2 border-t border-border px-4 py-3 sm:flex-row sm:justify-end sm:px-5 sm:py-3.5">
            <Button
              type="button"
              variant="secondary"
              disabled={enqueueMutation.isPending}
              onClick={onClose}
              className="min-h-[42px] sm:min-h-[40px]"
            >
              Cancel
            </Button>
            <Button
              type="submit"
              variant="primary"
              disabled={!canSubmit}
              className="min-h-[42px] sm:min-h-[40px]"
            >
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
 * (`POST /api/v1/jobs/mock`) with inline field-level validation, idempotency key reuse,
 * and PWA update protection.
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
