import {
  AlertCircle,
  ArrowUpRight,
  Ban,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Clock,
  FilterX,
  FlaskConical,
  ListChecks,
  PlayCircle,
  RefreshCw,
  RotateCcw,
  SlidersHorizontal,
  WifiOff,
  XCircle,
} from "lucide-react";
import { useCallback, useId, useMemo, useState } from "react";
import { Link, useLocation } from "react-router";

import { jobDetailPath } from "@/app/routes";
import { PageContainer } from "@/components/layout/PageContainer";
import { Alert, Badge, Button, Card, CardContent, Input, Skeleton } from "@/components/ui";
import { CancelJobDialog, RetryJobDialog } from "@/features/jobs/JobActionDialogs";
import { MockJobDialog } from "@/features/jobs/MockJobDialog";
import {
  countPollingEligibleJobs,
  evaluateJobRetryEligibility,
  formatJobApiError,
  formatJobTimestampCompact,
  formatJobTimestampLocal,
  formatJobTimestampUtc,
  formatJobTypeLabel,
  formatShortJobId,
  getBrowserTimezoneName,
  isJobCancellable,
  JOB_SORT_OPTIONS,
  JOB_STATUS_META,
  localDateEndToUtcIso,
  localDateStartToUtcIso,
  resolveMockCapabilityState,
} from "@/features/jobs/jobFormatters";
import { useJobsList, useJobsSummary } from "@/features/jobs/useJobs";
import { ACTIVE_JOBS_POLL_INTERVAL_MS, useJobsPolling } from "@/features/jobs/useJobsPolling";
import { WorkerAvailabilitySection } from "@/features/jobs/WorkerAvailabilitySection";
import { useActiveChannel } from "@/hooks/useActiveChannel";
import { cn } from "@/lib/cn";
import { isApiError } from "@/services/apiError";
import { DEFAULT_JOBS_PAGE_LIMIT, type JobsApiClient } from "@/services/jobsApi";
import {
  ALL_JOB_STATUSES,
  type JobListParams,
  type JobSortOrder,
  type JobStatus,
  type JobSubmissionResponse,
  type JobSummary,
} from "@/types/jobs";

export interface JobsDashboardPageProps {
  readonly jobsApi?: JobsApiClient;
  readonly pollIntervalMs?: number;
}

const STATUS_FILTER_TABS: readonly { readonly value: JobStatus | "all"; readonly label: string }[] =
  [
    { value: "all", label: "All" },
    ...ALL_JOB_STATUSES.map((status) => ({
      value: status,
      label: JOB_STATUS_META[status].label,
    })),
  ];

export function JobsDashboardPage({
  jobsApi,
  pollIntervalMs = ACTIVE_JOBS_POLL_INTERVAL_MS,
}: JobsDashboardPageProps = {}) {
  const location = useLocation();
  const { selectedChannelId, selectedChannel } = useActiveChannel();

  // Filter, sort, and server-side pagination state (channel scope comes solely from Global Channel Selector).
  const [statusFilter, setStatusFilter] = useState<JobStatus | "all">("all");
  const [jobTypeInput, setJobTypeInput] = useState("");
  const [createdFromDate, setCreatedFromDate] = useState("");
  const [createdToDate, setCreatedToDate] = useState("");
  const [sortOrder, setSortOrder] = useState<JobSortOrder>("created_at_desc");
  const [pageLimit, setPageLimit] = useState<number>(DEFAULT_JOBS_PAGE_LIMIT);
  const [offsetState, setOffsetState] = useState<{
    readonly channelId: string | null;
    readonly value: number;
  }>({ channelId: selectedChannelId, value: 0 });
  const offset = offsetState.channelId === selectedChannelId ? offsetState.value : 0;

  function setOffset(next: number | ((prev: number) => number)) {
    setOffsetState((prev) => {
      const base = prev.channelId === selectedChannelId ? prev.value : 0;
      const resolved = typeof next === "function" ? next(base) : next;
      return { channelId: selectedChannelId, value: resolved };
    });
  }

  // Action dialog, mobile filter drawer & feedback banner state.
  const [mobileFiltersOpen, setMobileFiltersOpen] = useState(false);
  const [mockDialogOpen, setMockDialogOpen] = useState(false);
  const [cancelTargetId, setCancelTargetId] = useState<string | null>(null);
  const [retryTargetId, setRetryTargetId] = useState<string | null>(null);
  const [actionNotice, setActionNotice] = useState<{
    readonly variant: "success" | "info";
    readonly title: string;
    readonly message: string;
    readonly linkJobId?: string;
  } | null>(null);

  const detailedFiltersId = useId();
  const jobTypeFilterId = useId();
  const dateFromId = useId();
  const dateToId = useId();
  const sortSelectId = useId();
  const pageSizeId = useId();

  const trimmedJobType = jobTypeInput.trim().toLowerCase();
  const createdAfterIso = createdFromDate ? localDateStartToUtcIso(createdFromDate) : null;
  const createdBeforeIso = createdToDate ? localDateEndToUtcIso(createdToDate) : null;
  const isDateRangeInvalid =
    createdAfterIso !== null && createdBeforeIso !== null && createdAfterIso > createdBeforeIso;

  const listParams: JobListParams = useMemo(
    () => ({
      channel_id: selectedChannelId,
      status: statusFilter === "all" ? null : statusFilter,
      job_type: trimmedJobType !== "" ? trimmedJobType : null,
      created_after: isDateRangeInvalid ? null : createdAfterIso,
      created_before: isDateRangeInvalid ? null : createdBeforeIso,
      sort: sortOrder,
      limit: pageLimit,
      offset,
    }),
    [
      selectedChannelId,
      statusFilter,
      trimmedJobType,
      isDateRangeInvalid,
      createdAfterIso,
      createdBeforeIso,
      sortOrder,
      pageLimit,
      offset,
    ],
  );

  const summaryQuery = useJobsSummary(selectedChannelId, { api: jobsApi });
  const listQuery = useJobsList(listParams, jobsApi);

  // Guard against stale summary/list responses from an earlier channel scope.
  const scopedSummary =
    summaryQuery.data && summaryQuery.data.scope.channel_id === selectedChannelId
      ? summaryQuery.data
      : undefined;

  // Strictly non-production dev-only mock job capability gate driven by fresh
  // authoritative scoped backend summary data (fails closed whenever unavailable,
  // errored, placeholder, disabled, or restricted by production frontend env).
  const mockCapability = resolveMockCapabilityState({
    summary: scopedSummary,
    isError: summaryQuery.isError,
    isPlaceholderData: summaryQuery.isPlaceholderData,
  });
  const mockJobsEnabled = mockCapability === "enabled";

  const summaryCounts = scopedSummary?.counts_by_status ?? listQuery.data?.counts_by_status;
  // Owner-approved Issue #49 Neon-safe polling eligibility:
  // ONLY queued + running + cancel_requested (strictly excludes retry_scheduled!).
  const eligibleActiveJobsCount = countPollingEligibleJobs(summaryCounts);

  const hasFatalQueryError = summaryQuery.isError || listQuery.isError;

  const handleBackgroundPoll = useCallback(async () => {
    await Promise.all([summaryQuery.backgroundRefetch(), listQuery.backgroundRefetch()]);
  }, [listQuery, summaryQuery]);

  const polling = useJobsPolling({
    hasEligibleActiveJobs: eligibleActiveJobsCount > 0,
    enabled: !hasFatalQueryError,
    intervalMs: pollIntervalMs,
    onPoll: handleBackgroundPoll,
  });

  const isRefreshing =
    (summaryQuery.isFetching && !summaryQuery.isLoading) ||
    (listQuery.isFetching && !listQuery.isLoading);

  // Prefer backend authoritative observed_at so "Last updated" and worker heartbeats share one clock.
  const lastUpdatedIso = useMemo(() => {
    if (scopedSummary?.observed_at) {
      return scopedSummary.observed_at;
    }
    const latestMs = Math.max(summaryQuery.dataUpdatedAt, listQuery.dataUpdatedAt);
    if (latestMs <= 0) {
      return null;
    }
    return new Date(latestMs).toISOString();
  }, [listQuery.dataUpdatedAt, scopedSummary?.observed_at, summaryQuery.dataUpdatedAt]);

  async function handleManualRefresh() {
    if (!polling.isOnline) {
      return;
    }
    await Promise.all([summaryQuery.refetch(), listQuery.refetch()]);
  }

  function handleClearFilters() {
    setStatusFilter("all");
    setJobTypeInput("");
    setCreatedFromDate("");
    setCreatedToDate("");
    setSortOrder("created_at_desc");
    setPageLimit(DEFAULT_JOBS_PAGE_LIMIT);
    setOffset(0);
  }

  const detailedFilterCount =
    (trimmedJobType !== "" ? 1 : 0) +
    (createdFromDate !== "" ? 1 : 0) +
    (createdToDate !== "" ? 1 : 0) +
    (sortOrder !== "created_at_desc" ? 1 : 0) +
    (pageLimit !== DEFAULT_JOBS_PAGE_LIMIT ? 1 : 0);

  const hasActiveFilters = statusFilter !== "all" || detailedFilterCount > 0;

  const items = listQuery.data?.items ?? [];
  const totalItems = listQuery.data?.pagination.total ?? 0;
  const pageStart = totalItems === 0 ? 0 : offset + 1;
  const pageEnd = Math.min(totalItems, offset + items.length);
  const canPrevPage = offset > 0;
  const canNextPage = offset + pageLimit < totalItems;

  const cancelTargetJob = cancelTargetId
    ? (items.find((item) => item.id === cancelTargetId) ?? null)
    : null;
  const retryTargetJob = retryTargetId
    ? (items.find((item) => item.id === retryTargetId) ?? null)
    : null;

  const primaryError = listQuery.error ?? summaryQuery.error;
  const primaryErrorMessage = primaryError
    ? formatJobApiError(primaryError, "Unable to load background jobs.")
    : null;
  const isRateLimited = isApiError(primaryError) && primaryError.code === "rate_limited";

  const browserTz = getBrowserTimezoneName();
  const scopeLabel = selectedChannel
    ? `Scoped to ${selectedChannel.display_name}`
    : "Workspace-wide across all channels";

  const summaryMetrics = [
    {
      label: "Queued",
      count: summaryCounts?.queued ?? 0,
      status: "queued" as const,
      icon: Clock,
      iconClass: "text-[var(--vf-info-fg)]",
    },
    {
      label: "Running",
      count: summaryCounts?.running ?? 0,
      status: "running" as const,
      icon: PlayCircle,
      iconClass: "text-accent",
    },
    {
      label: "Retry Scheduled",
      count: summaryCounts?.retry_scheduled ?? 0,
      status: "retry_scheduled" as const,
      icon: RefreshCw,
      iconClass: "text-[var(--vf-warning-fg)]",
    },
    {
      label: "Completed",
      count: summaryCounts?.completed ?? 0,
      status: "completed" as const,
      icon: CheckCircle2,
      iconClass: "text-[var(--vf-success-fg)]",
    },
    {
      label: "Failed",
      count: summaryCounts?.failed ?? 0,
      status: "failed" as const,
      icon: AlertCircle,
      iconClass: "text-[var(--vf-error-fg)]",
    },
    {
      label: "Cancelled",
      count: summaryCounts?.cancelled ?? 0,
      status: "cancelled" as const,
      icon: Ban,
      iconClass: "text-foreground-muted",
    },
  ];

  const cancelRequestedCount = summaryCounts?.cancel_requested ?? 0;

  async function refreshAfterConflict() {
    await Promise.all([summaryQuery.refetch(), listQuery.refetch()]);
  }

  function handleCancelSuccess(updated: JobSummary) {
    setActionNotice({
      variant: updated.status === "cancelled" ? "success" : "info",
      title: updated.status === "cancelled" ? "Job cancelled" : "Cancellation requested",
      message:
        updated.status === "cancelled"
          ? `${formatJobTypeLabel(updated.job_type)} (${formatShortJobId(updated.id)}) was cancelled immediately.`
          : `Cooperative cancellation was requested for ${formatJobTypeLabel(updated.job_type)} (${formatShortJobId(updated.id)}).`,
      linkJobId: updated.id,
    });
  }

  function handleRetrySuccess(result: JobSubmissionResponse) {
    setActionNotice({
      variant: "success",
      title: result.idempotent_replay ? "Existing retry returned" : "Retry job queued",
      message: result.idempotent_replay
        ? `Returned existing linked retry job (${formatShortJobId(result.job.id)}).`
        : `Created new queued retry job (${formatShortJobId(result.job.id)}) linked to the original job.`,
      linkJobId: result.job.id,
    });
  }

  function handleMockJobSuccess(result: JobSubmissionResponse) {
    setActionNotice({
      variant: result.channel_status_warning ? "info" : "success",
      title: result.idempotent_replay
        ? "Existing simulated job returned"
        : "Simulated mock job queued",
      message: result.channel_status_warning
        ? `${formatJobTypeLabel(result.job.job_type)} (${formatShortJobId(result.job.id)}) queued. ${result.channel_status_warning}`
        : `${formatJobTypeLabel(result.job.job_type)} (${formatShortJobId(result.job.id)}) queued for ${result.job.channel_display_name}.`,
      linkJobId: result.job.id,
    });
  }

  return (
    <PageContainer
      title="Jobs"
      description={`${scopeLabel} · Background queue health, worker status, and execution history.`}
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant={polling.isPollingActive ? "accent" : "outline"} aria-live="polite">
            {polling.statusLabel}
          </Badge>
          {mockJobsEnabled && (
            <Button
              type="button"
              variant="primary"
              size="sm"
              disabled={!polling.isOnline}
              onClick={() => setMockDialogOpen(true)}
              className="min-h-[44px] sm:min-h-[40px]"
            >
              <FlaskConical className="h-4 w-4" aria-hidden="true" />
              <span>Run Mock Job</span>
              <span className="rounded bg-black/20 px-1.5 py-0.5 text-[10px] font-semibold tracking-wide uppercase">
                Dev Only
              </span>
            </Button>
          )}
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={!polling.isOnline || isRefreshing}
            aria-label="Refresh jobs and worker status"
            onClick={() => {
              void handleManualRefresh();
            }}
            className="min-h-[44px] sm:min-h-[40px]"
          >
            <RefreshCw
              className={isRefreshing ? "h-4 w-4 animate-spin" : "h-4 w-4"}
              aria-hidden="true"
            />
            <span>{isRefreshing ? "Refreshing…" : "Refresh"}</span>
          </Button>
        </div>
      }
    >
      {/* Truthful last-updated & timezone bar */}
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 text-xs text-foreground-muted">
        <span className="inline-flex flex-wrap items-center gap-x-1.5 gap-y-0.5">
          <Clock className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          {lastUpdatedIso ? (
            <>
              <span>Last updated ({browserTz}):</span>
              <time
                dateTime={lastUpdatedIso}
                title={formatJobTimestampUtc(lastUpdatedIso)}
                className="font-medium whitespace-nowrap text-foreground"
              >
                {formatJobTimestampLocal(lastUpdatedIso)}
              </time>
            </>
          ) : (
            <span>Loading latest queue snapshot…</span>
          )}
        </span>
        {scopedSummary && (
          <span className="tabular-nums">
            {scopedSummary.capacity.queued_channel !== null ? (
              <>
                Channel queue:{" "}
                <strong className="font-semibold text-foreground">
                  {scopedSummary.capacity.queued_channel}/
                  {scopedSummary.capacity.max_queued_per_channel}
                </strong>{" "}
                · Global:{" "}
                <strong className="font-semibold text-foreground">
                  {scopedSummary.capacity.queued_global}/{scopedSummary.capacity.max_queued_global}
                </strong>
              </>
            ) : (
              <>
                Global queue capacity:{" "}
                <strong className="font-semibold text-foreground">
                  {scopedSummary.capacity.queued_global}/{scopedSummary.capacity.max_queued_global}
                </strong>
              </>
            )}
          </span>
        )}
      </div>

      {/* Offline / error / rate-limit / action confirmation banners */}
      {!polling.isOnline && (
        <Alert variant="warning" title="Browser offline">
          <div className="flex items-center gap-2">
            <WifiOff className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>
              Automatic polling is paused while offline. Reconnect and refresh to view live queue
              updates.
            </span>
          </div>
        </Alert>
      )}

      {actionNotice && (
        <Alert variant={actionNotice.variant} title={actionNotice.title}>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span>{actionNotice.message}</span>
            <div className="flex items-center gap-2">
              {actionNotice.linkJobId && (
                <Link
                  to={jobDetailPath(actionNotice.linkJobId)}
                  state={{ from: `${location.pathname}${location.search}` }}
                  className="inline-flex min-h-[36px] items-center gap-1 font-medium underline underline-offset-4"
                >
                  <span>View job</span>
                  <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
                </Link>
              )}
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => setActionNotice(null)}
                className="h-8 px-2 text-xs"
              >
                Dismiss
              </Button>
            </div>
          </div>
        </Alert>
      )}

      {primaryErrorMessage && (
        <Alert
          variant={isRateLimited ? "warning" : "error"}
          title={isRateLimited ? "Rate limit reached" : "Unable to load jobs"}
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <span>{primaryErrorMessage}</span>
            <Button
              type="button"
              variant="secondary"
              size="sm"
              disabled={!polling.isOnline || isRefreshing}
              onClick={() => {
                void handleManualRefresh();
              }}
            >
              Try again
            </Button>
          </div>
        </Alert>
      )}

      {/* Section B — Worker Availability */}
      <WorkerAvailabilitySection
        summary={scopedSummary}
        isLoading={summaryQuery.isLoading}
        isError={summaryQuery.isError}
        isOnline={polling.isOnline}
        errorMessage={
          summaryQuery.error
            ? formatJobApiError(summaryQuery.error, "Unable to load worker availability.")
            : null
        }
      />

      {/* Section C — Queue Summary (6 primary metrics with icons, single count + distinct cancellation notice) */}
      <section aria-label="Queue summary" className="space-y-2">
        <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 xl:grid-cols-6">
          {summaryMetrics.map((metric) => {
            const isSelected = statusFilter === metric.status;
            const StatusIcon = metric.icon;
            return (
              <button
                key={metric.status}
                type="button"
                onClick={() => {
                  setStatusFilter(isSelected ? "all" : metric.status);
                  setOffset(0);
                }}
                aria-pressed={isSelected}
                className={cn(
                  "flex min-h-[68px] cursor-pointer flex-col justify-between rounded-xl border bg-card px-3 py-2.5 text-left transition-colors duration-150",
                  "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]",
                  isSelected
                    ? "border-accent bg-accent-surface/40"
                    : "border-border hover:border-accent/50 hover:bg-surface-secondary/50",
                )}
              >
                <div className="flex items-center justify-between gap-1.5">
                  <span className="truncate text-xs font-medium text-foreground-secondary">
                    {metric.label}
                  </span>
                  <StatusIcon
                    className={cn("h-3.5 w-3.5 shrink-0", metric.iconClass)}
                    aria-hidden="true"
                  />
                </div>
                {summaryQuery.isLoading && !summaryCounts ? (
                  <Skeleton className="mt-1.5 h-6 w-10" />
                ) : (
                  <p className="mt-1 font-display text-xl font-semibold tabular-nums text-foreground">
                    {metric.count}
                  </p>
                )}
              </button>
            );
          })}
        </div>

        {/* Truthful representation of cancel_requested without counting it as cancelled */}
        {cancelRequestedCount > 0 && (
          <div
            role="status"
            className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--vf-warning-border)] bg-[var(--vf-warning-bg)] px-3.5 py-2 text-xs text-[var(--vf-warning-fg)]"
          >
            <span>
              <strong className="font-semibold tabular-nums">{cancelRequestedCount}</strong> running{" "}
              {cancelRequestedCount === 1 ? "job has" : "jobs have"} a pending cancellation request
              and {cancelRequestedCount === 1 ? "is" : "are"} waiting for the worker to stop.
            </span>
            <button
              type="button"
              onClick={() => {
                setStatusFilter("cancel_requested");
                setOffset(0);
              }}
              className="min-h-[36px] cursor-pointer font-semibold underline underline-offset-4 sm:min-h-[30px]"
            >
              View cancellation requests
            </button>
          </div>
        )}
      </section>

      {/* Section D — Filters & Controls */}
      <Card aria-label="Job filters">
        <CardContent className="space-y-3 py-3">
          {/* Status filter tabs + mobile detailed-filter disclosure */}
          <div className="flex flex-col gap-2 md:flex-row md:items-center md:justify-between">
            <div
              role="tablist"
              aria-label="Filter jobs by status"
              className="-mx-1 flex items-center gap-1.5 overflow-x-auto px-1 pb-0.5"
            >
              {STATUS_FILTER_TABS.map((tab) => {
                const active = statusFilter === tab.value;
                const tabCount =
                  tab.value === "all"
                    ? summaryCounts
                      ? Object.values(summaryCounts).reduce((acc, n) => acc + n, 0)
                      : null
                    : (summaryCounts?.[tab.value] ?? null);
                return (
                  <button
                    key={tab.value}
                    role="tab"
                    type="button"
                    aria-selected={active}
                    onClick={() => {
                      setStatusFilter(tab.value);
                      setOffset(0);
                    }}
                    className={cn(
                      "inline-flex min-h-[44px] shrink-0 cursor-pointer items-center gap-1.5 rounded-lg border px-3 text-xs font-medium whitespace-nowrap transition-colors sm:min-h-[34px]",
                      "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]",
                      active
                        ? "border-accent bg-accent-surface font-semibold text-accent"
                        : "border-border bg-background text-foreground-secondary hover:bg-surface-secondary hover:text-foreground",
                    )}
                  >
                    <span>{tab.label}</span>
                    {tabCount !== null && (
                      <span className="tabular-nums opacity-75">({tabCount})</span>
                    )}
                  </button>
                );
              })}
            </div>

            {/* Mobile collapsible detailed-filters toggle + quick clear */}
            <div className="flex items-center justify-between gap-2 md:hidden">
              <button
                type="button"
                aria-expanded={mobileFiltersOpen}
                aria-controls={detailedFiltersId}
                onClick={() => setMobileFiltersOpen((prev) => !prev)}
                className="inline-flex min-h-[44px] cursor-pointer items-center gap-2 rounded-lg border border-border bg-surface-secondary/70 px-3 text-xs font-medium text-foreground transition-colors hover:bg-surface-secondary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              >
                <SlidersHorizontal className="h-3.5 w-3.5 text-accent" aria-hidden="true" />
                <span>
                  Filters
                  {detailedFilterCount > 0 ? ` (${detailedFilterCount})` : ""}
                </span>
                {mobileFiltersOpen ? (
                  <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
                )}
              </button>

              {hasActiveFilters && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={handleClearFilters}
                  className="min-h-[44px] text-xs"
                >
                  <FilterX className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Clear filters</span>
                </Button>
              )}
            </div>
          </div>

          {/* Detailed filters: collapsible on mobile (< md), inline row on md+ */}
          <div
            id={detailedFiltersId}
            className={cn(
              "grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-12",
              mobileFiltersOpen ? "grid" : "hidden md:grid",
            )}
          >
            <div className="sm:col-span-2 lg:col-span-3">
              <label
                htmlFor={jobTypeFilterId}
                className="mb-1 block text-[11px] font-medium text-foreground-secondary"
              >
                Job type
              </label>
              <Input
                id={jobTypeFilterId}
                type="text"
                value={jobTypeInput}
                onChange={(event) => {
                  setJobTypeInput(event.target.value);
                  setOffset(0);
                }}
                placeholder="e.g. mock_noop"
                className="min-h-[44px] text-xs sm:min-h-[36px]"
              />
            </div>

            <div className="lg:col-span-3">
              <label
                htmlFor={dateFromId}
                className="mb-1 block text-[11px] font-medium text-foreground-secondary"
              >
                Created from ({browserTz})
              </label>
              <Input
                id={dateFromId}
                type="date"
                value={createdFromDate}
                onChange={(event) => {
                  setCreatedFromDate(event.target.value);
                  setOffset(0);
                }}
                className="min-h-[44px] text-xs sm:min-h-[36px]"
              />
            </div>

            <div className="lg:col-span-3">
              <label
                htmlFor={dateToId}
                className="mb-1 block text-[11px] font-medium text-foreground-secondary"
              >
                Created to ({browserTz})
              </label>
              <Input
                id={dateToId}
                type="date"
                value={createdToDate}
                onChange={(event) => {
                  setCreatedToDate(event.target.value);
                  setOffset(0);
                }}
                className="min-h-[44px] text-xs sm:min-h-[36px]"
              />
            </div>

            <div className="lg:col-span-2">
              <label
                htmlFor={sortSelectId}
                className="mb-1 block text-[11px] font-medium text-foreground-secondary"
              >
                Sort by
              </label>
              <select
                id={sortSelectId}
                value={sortOrder}
                onChange={(event) => {
                  setSortOrder(event.target.value as JobSortOrder);
                  setOffset(0);
                }}
                className="min-h-[44px] w-full rounded-lg border border-border bg-background px-2.5 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] sm:min-h-[36px]"
              >
                {JOB_SORT_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </div>

            <div className="lg:col-span-1">
              <label
                htmlFor={pageSizeId}
                className="mb-1 block text-[11px] font-medium text-foreground-secondary"
              >
                Rows
              </label>
              <select
                id={pageSizeId}
                value={pageLimit}
                onChange={(event) => {
                  setPageLimit(Number.parseInt(event.target.value, 10));
                  setOffset(0);
                }}
                className="min-h-[44px] w-full rounded-lg border border-border bg-background px-2 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] sm:min-h-[36px]"
              >
                <option value={20}>20</option>
                <option value={50}>50</option>
              </select>
            </div>
          </div>

          {isDateRangeInvalid && (
            <Alert variant="warning" title="Invalid date range">
              The &ldquo;Created from&rdquo; date must be on or before the &ldquo;Created to&rdquo;
              date.
            </Alert>
          )}

          {hasActiveFilters && (
            <div className="hidden items-center justify-end md:flex">
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={handleClearFilters}
                className="min-h-[34px] text-xs"
              >
                <FilterX className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Clear filters</span>
              </Button>
            </div>
          )}
        </CardContent>
      </Card>

      {/* Section E & F — Jobs List (Desktop Table + Mobile Cards + Empty/Loading States) */}
      <Card aria-label="Background jobs list">
        <CardContent className="p-0">
          {listQuery.isLoading && !listQuery.data ? (
            <div className="space-y-3 p-4" aria-busy="true">
              <Skeleton className="h-12 w-full rounded-xl" />
              <Skeleton className="h-12 w-full rounded-xl" />
              <Skeleton className="h-12 w-full rounded-xl" />
            </div>
          ) : items.length === 0 ? (
            <div className="flex flex-col items-center justify-center px-6 py-12 text-center">
              <span className="mb-3 inline-flex h-11 w-11 items-center justify-center rounded-xl bg-accent-surface text-accent">
                <ListChecks className="h-5 w-5" aria-hidden="true" />
              </span>
              <h2 className="font-display text-base font-semibold text-foreground">
                {hasActiveFilters
                  ? "No jobs match your filters"
                  : selectedChannel
                    ? `No jobs for ${selectedChannel.display_name}`
                    : "No background jobs yet"}
              </h2>
              <p className="mt-1 max-w-md text-xs leading-relaxed text-foreground-secondary">
                {hasActiveFilters
                  ? "Adjust or clear your active status, job type, or date range filters to view other jobs."
                  : selectedChannel
                    ? "Background jobs submitted for this channel will appear here with live progress and attempt history."
                    : "Background generation, rendering, and publishing jobs will appear here once submitted."}
              </p>
              {hasActiveFilters && (
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  onClick={handleClearFilters}
                  className="mt-4 min-h-[44px]"
                >
                  Clear filters
                </Button>
              )}
            </div>
          ) : (
            <>
              {/* Desktop Data Table (lg+) */}
              <div className="hidden overflow-x-auto lg:block">
                <table className="w-full border-collapse text-left text-xs">
                  <thead>
                    <tr className="border-b border-border bg-surface-secondary/60 text-[11px] font-semibold uppercase tracking-wider text-foreground-muted">
                      <th scope="col" className="px-3 py-3">
                        Job
                      </th>
                      <th scope="col" className="px-3 py-3">
                        Channel
                      </th>
                      <th scope="col" className="px-3 py-3">
                        Status
                      </th>
                      <th scope="col" className="px-3 py-3">
                        Progress
                      </th>
                      <th scope="col" className="px-3 py-3">
                        Attempts
                      </th>
                      <th scope="col" className="px-3 py-3">
                        Timing
                      </th>
                      <th scope="col" className="px-3 py-3 text-right">
                        Actions
                      </th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border/70">
                    {items.map((job) => {
                      const statusMeta = JOB_STATUS_META[job.status];
                      const canCancel = isJobCancellable(job.status);
                      const canRetry = evaluateJobRetryEligibility(job, { mockCapability }).allowed;
                      const showProgress =
                        job.status === "running" || job.status === "cancel_requested";
                      return (
                        <tr
                          key={job.id}
                          className="transition-colors hover:bg-surface-secondary/40"
                        >
                          <td className="min-w-[160px] max-w-[210px] px-3 py-3 align-top">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <Link
                                to={jobDetailPath(job.id)}
                                state={{ from: `${location.pathname}${location.search}` }}
                                title={formatJobTypeLabel(job.job_type)}
                                className="font-semibold text-foreground hover:text-accent hover:underline"
                              >
                                {formatJobTypeLabel(job.job_type)}
                              </Link>
                              {job.is_simulated && <Badge variant="outline">Simulated</Badge>}
                            </div>
                            <p
                              title={job.id}
                              className="mt-0.5 truncate font-mono text-[11px] text-foreground-secondary"
                            >
                              {formatShortJobId(job.id)}
                            </p>
                            {job.last_error_message && (
                              <p
                                title={job.last_error_message}
                                className="mt-1 line-clamp-1 text-[11px] text-[var(--vf-error-fg)]"
                              >
                                {job.last_error_message}
                              </p>
                            )}
                          </td>

                          <td className="min-w-[100px] max-w-[125px] px-3 py-3 align-top">
                            <p
                              title={job.channel_display_name}
                              className="truncate font-medium text-foreground"
                            >
                              {job.channel_display_name}
                            </p>
                            <p className="truncate text-[11px] text-foreground-secondary">
                              @{job.channel_slug}
                            </p>
                          </td>

                          <td className="px-3 py-3 align-top whitespace-nowrap">
                            <Badge variant={statusMeta.variant}>{statusMeta.label}</Badge>
                          </td>

                          <td className="w-[155px] max-w-[155px] px-3 py-3 align-top">
                            {showProgress ? (
                              <div className="w-[140px] max-w-[140px] space-y-1">
                                <div className="flex min-w-0 items-center justify-between gap-2 text-[11px]">
                                  <span
                                    title={job.progress_message ?? "Executing…"}
                                    className="min-w-0 flex-1 truncate text-foreground-secondary"
                                  >
                                    {job.progress_message ?? "Executing…"}
                                  </span>
                                  <span className="shrink-0 font-semibold tabular-nums text-foreground">
                                    {job.progress_percent}%
                                  </span>
                                </div>
                                <div
                                  role="progressbar"
                                  aria-label={`${formatJobTypeLabel(job.job_type)} progress`}
                                  aria-valuemin={0}
                                  aria-valuemax={100}
                                  aria-valuenow={job.progress_percent}
                                  className="h-1.5 w-full overflow-hidden rounded-full bg-surface-secondary"
                                >
                                  <div
                                    className="h-full rounded-full bg-accent transition-[width] duration-200"
                                    style={{
                                      width: `${Math.min(100, Math.max(0, job.progress_percent))}%`,
                                    }}
                                  />
                                </div>
                              </div>
                            ) : (
                              <span className="tabular-nums text-foreground-secondary">
                                {job.status === "completed" ? "100%" : `${job.progress_percent}%`}
                              </span>
                            )}
                          </td>

                          <td className="px-3 py-3 align-top whitespace-nowrap tabular-nums text-foreground">
                            {job.attempt_count} / {job.max_attempts}
                          </td>

                          <td className="px-3 py-3 align-top whitespace-nowrap text-[11px] text-foreground-secondary">
                            <p title={formatJobTimestampUtc(job.created_at)}>
                              Created:{" "}
                              <time dateTime={job.created_at} className="whitespace-nowrap">
                                {formatJobTimestampCompact(job.created_at)}
                              </time>
                            </p>
                            {job.completed_at ? (
                              <p title={formatJobTimestampUtc(job.completed_at)}>
                                Finished:{" "}
                                <time dateTime={job.completed_at} className="whitespace-nowrap">
                                  {formatJobTimestampCompact(job.completed_at)}
                                </time>
                              </p>
                            ) : job.status === "retry_scheduled" ? (
                              <p title={formatJobTimestampUtc(job.scheduled_for)}>
                                Next try:{" "}
                                <time dateTime={job.scheduled_for} className="whitespace-nowrap">
                                  {formatJobTimestampCompact(job.scheduled_for)}
                                </time>
                              </p>
                            ) : job.started_at ? (
                              <p title={formatJobTimestampUtc(job.started_at)}>
                                Started:{" "}
                                <time dateTime={job.started_at} className="whitespace-nowrap">
                                  {formatJobTimestampCompact(job.started_at)}
                                </time>
                              </p>
                            ) : null}
                          </td>

                          <td className="px-3 py-3 align-top text-right whitespace-nowrap">
                            <div className="inline-flex items-center justify-end gap-1.5">
                              <Link
                                to={jobDetailPath(job.id)}
                                state={{ from: `${location.pathname}${location.search}` }}
                                className="inline-flex h-8 items-center gap-1 rounded-lg border border-border bg-background px-2.5 text-xs font-medium text-foreground transition-colors hover:bg-surface-secondary"
                              >
                                <span>Details</span>
                              </Link>
                              {canCancel && (
                                <Button
                                  type="button"
                                  variant="ghost"
                                  size="sm"
                                  onClick={() => setCancelTargetId(job.id)}
                                  className="h-8 px-2.5 text-xs text-[var(--vf-error-fg)] hover:bg-[var(--vf-error-bg)]"
                                >
                                  <XCircle className="h-3.5 w-3.5" aria-hidden="true" />
                                  <span>Cancel</span>
                                </Button>
                              )}
                              {canRetry && (
                                <Button
                                  type="button"
                                  variant="secondary"
                                  size="sm"
                                  onClick={() => setRetryTargetId(job.id)}
                                  className="h-8 px-2.5 text-xs"
                                >
                                  <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                                  <span>Retry</span>
                                </Button>
                              )}
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>

              {/* Mobile & Tablet Responsive Cards (< lg) */}
              <ul className="divide-y divide-border/70 lg:hidden">
                {items.map((job) => {
                  const statusMeta = JOB_STATUS_META[job.status];
                  const canCancel = isJobCancellable(job.status);
                  const canRetry = evaluateJobRetryEligibility(job, { mockCapability }).allowed;
                  const showProgress =
                    job.status === "running" || job.status === "cancel_requested";
                  return (
                    <li key={job.id} className="space-y-2.5 p-4">
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div className="min-w-0 flex-1 space-y-0.5">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <Link
                              to={jobDetailPath(job.id)}
                              state={{ from: `${location.pathname}${location.search}` }}
                              className="break-words text-sm font-semibold text-foreground hover:text-accent"
                            >
                              {formatJobTypeLabel(job.job_type)}
                            </Link>
                            {job.is_simulated && <Badge variant="outline">Simulated</Badge>}
                          </div>
                          <p className="break-all font-mono text-[11px] text-foreground-muted">
                            {formatShortJobId(job.id)} · {job.channel_display_name}
                          </p>
                        </div>
                        <Badge variant={statusMeta.variant}>{statusMeta.label}</Badge>
                      </div>

                      {showProgress && (
                        <div className="space-y-1">
                          <div className="flex items-center justify-between gap-2 text-xs">
                            <span className="truncate text-foreground-secondary">
                              {job.progress_message ?? "Executing…"}
                            </span>
                            <span className="font-semibold tabular-nums text-foreground">
                              {job.progress_percent}%
                            </span>
                          </div>
                          <div
                            role="progressbar"
                            aria-label={`${formatJobTypeLabel(job.job_type)} progress`}
                            aria-valuemin={0}
                            aria-valuemax={100}
                            aria-valuenow={job.progress_percent}
                            className="h-2 w-full overflow-hidden rounded-full bg-surface-secondary"
                          >
                            <div
                              className="h-full rounded-full bg-accent transition-[width] duration-200"
                              style={{
                                width: `${Math.min(100, Math.max(0, job.progress_percent))}%`,
                              }}
                            />
                          </div>
                        </div>
                      )}

                      {job.last_error_message && (
                        <p className="break-words rounded-lg bg-[var(--vf-error-bg)] px-2.5 py-1.5 text-xs text-[var(--vf-error-fg)]">
                          {job.last_error_message}
                        </p>
                      )}

                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-foreground-secondary">
                        <span className="tabular-nums">
                          Attempts: {job.attempt_count}/{job.max_attempts}
                        </span>
                        <span title={formatJobTimestampUtc(job.created_at)}>
                          Created:{" "}
                          <time dateTime={job.created_at} className="whitespace-nowrap">
                            {formatJobTimestampCompact(job.created_at)}
                          </time>
                        </span>
                        {job.status === "retry_scheduled" && (
                          <span title={formatJobTimestampUtc(job.scheduled_for)}>
                            Next try:{" "}
                            <time dateTime={job.scheduled_for} className="whitespace-nowrap">
                              {formatJobTimestampCompact(job.scheduled_for)}
                            </time>
                          </span>
                        )}
                      </div>

                      <div className="flex flex-wrap gap-2 pt-1">
                        <Link
                          to={jobDetailPath(job.id)}
                          state={{ from: `${location.pathname}${location.search}` }}
                          className="inline-flex min-h-[44px] flex-1 items-center justify-center gap-1.5 rounded-lg border border-border bg-surface-secondary px-3 text-xs font-medium text-foreground hover:bg-accent-surface hover:text-accent"
                        >
                          <span>Inspect Details</span>
                          <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
                        </Link>
                        {canCancel && (
                          <Button
                            type="button"
                            variant="destructive"
                            size="sm"
                            onClick={() => setCancelTargetId(job.id)}
                            className="min-h-[44px] px-3.5 text-xs"
                          >
                            <XCircle className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>Cancel</span>
                          </Button>
                        )}
                        {canRetry && (
                          <Button
                            type="button"
                            variant="secondary"
                            size="sm"
                            onClick={() => setRetryTargetId(job.id)}
                            className="min-h-[44px] px-3.5 text-xs"
                          >
                            <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>Retry</span>
                          </Button>
                        )}
                      </div>
                    </li>
                  );
                })}
              </ul>

              {/* Server-side pagination footer */}
              <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border px-4 py-3 text-xs">
                <p className="tabular-nums text-foreground-muted">
                  Showing <strong className="font-semibold text-foreground">{pageStart}</strong>–
                  <strong className="font-semibold text-foreground">{pageEnd}</strong> of{" "}
                  <strong className="font-semibold text-foreground">{totalItems}</strong> jobs
                </p>
                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    disabled={!canPrevPage || listQuery.isFetching}
                    onClick={() => setOffset((prev) => Math.max(0, prev - pageLimit))}
                    className="min-h-[44px] sm:min-h-[36px]"
                  >
                    <ChevronLeft className="h-4 w-4" aria-hidden="true" />
                    <span>Previous</span>
                  </Button>
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    disabled={!canNextPage || listQuery.isFetching}
                    onClick={() => setOffset((prev) => prev + pageLimit)}
                    className="min-h-[44px] sm:min-h-[36px]"
                  >
                    <span>Next</span>
                    <ChevronRight className="h-4 w-4" aria-hidden="true" />
                  </Button>
                </div>
              </div>
            </>
          )}
        </CardContent>
      </Card>

      <CancelJobDialog
        job={cancelTargetJob}
        api={jobsApi}
        onClose={() => setCancelTargetId(null)}
        onSuccess={handleCancelSuccess}
        onRefreshJob={refreshAfterConflict}
      />

      <RetryJobDialog
        job={retryTargetJob}
        isChannelArchived={
          selectedChannel?.id === retryTargetJob?.channel_id &&
          selectedChannel?.status === "archived"
        }
        mockCapability={mockCapability}
        api={jobsApi}
        onClose={() => setRetryTargetId(null)}
        onSuccess={handleRetrySuccess}
        onRefreshJob={refreshAfterConflict}
      />

      <MockJobDialog
        open={mockDialogOpen}
        mockJobsEnabled={mockJobsEnabled}
        isOnline={polling.isOnline}
        api={jobsApi}
        onClose={() => setMockDialogOpen(false)}
        onSuccess={handleMockJobSuccess}
      />
    </PageContainer>
  );
}
