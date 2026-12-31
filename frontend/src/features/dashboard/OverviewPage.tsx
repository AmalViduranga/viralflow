import {
  Activity,
  AlertTriangle,
  ArrowUpRight,
  Bot,
  CalendarClock,
  CheckCircle2,
  Cpu,
  Database,
  Edit3,
  Layers,
  ListChecks,
  MonitorSmartphone,
  Plus,
  RefreshCw,
  Server,
  ShieldCheck,
  Tv,
  WifiOff,
  X,
  XCircle,
} from "lucide-react";
import { Link } from "react-router";

import { channelDetailPath, channelEditPath, ROUTES } from "@/app/routes";
import { PageContainer } from "@/components/layout/PageContainer";
import {
  Alert,
  Badge,
  type BadgeVariant,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  Skeleton,
} from "@/components/ui";
import {
  AUTOMATION_MODE_LABELS,
  CHANNEL_STATUS_META,
  formatBlockingReason,
  formatChannelMutationError,
  formatUtcInstant,
  getChannelInitials,
  WEEKDAY_SHORT_LABELS,
} from "@/features/channels/channelFormatters";
import { DestinationReadinessRow } from "@/features/channels/PlatformBadges";
import { useChannelSchedulePreview } from "@/features/channels/useChannels";
import { useSystemHealth } from "@/features/dashboard/useSystemHealth";
import {
  classifyWorkerFleet,
  formatJobApiError,
  formatJobTimestampCompact,
  formatJobTimestampUtc,
} from "@/features/jobs/jobFormatters";
import { useJobsSummary } from "@/features/jobs/useJobs";
import { useActiveChannel } from "@/hooks/useActiveChannel";
import { useAuth } from "@/hooks/useAuth";
import { isAuthFailureError } from "@/services/apiError";
import type { ChannelsApiClient } from "@/services/channelsApi";
import type { HealthApiClient } from "@/services/healthApi";
import type { JobsApiClient } from "@/services/jobsApi";
import type { OverallSystemStatus, ServiceCheckState } from "@/types/health";

export interface OverviewPageProps {
  readonly healthApi?: HealthApiClient;
  readonly channelsApi?: ChannelsApiClient;
  readonly jobsApi?: JobsApiClient;
  readonly pollIntervalMs?: number;
}

function getBrowserTimezoneName(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "Browser local";
  } catch {
    return "Browser local";
  }
}

function toFiniteNonNegativeInt(value: unknown): number | null {
  if (
    typeof value !== "number" ||
    !Number.isFinite(value) ||
    !Number.isInteger(value) ||
    value < 0
  ) {
    return null;
  }
  return value;
}

function formatDestinationBreakdown(
  activeRaw: unknown,
  pendingRaw: unknown,
  totalRaw: unknown,
): string {
  const active = toFiniteNonNegativeInt(activeRaw);
  const pending = toFiniteNonNegativeInt(pendingRaw);
  const total = toFiniteNonNegativeInt(totalRaw);
  if (active === null || pending === null || total === null) {
    return "Unavailable";
  }
  if (total === 0) {
    return "0 configured";
  }
  const inactive = Math.max(0, total - active - pending);
  const parts = [`${active} connected`, `${pending} pending OAuth`];
  if (inactive > 0) {
    parts.push(`${inactive} inactive`);
  }
  return parts.join(" · ");
}

function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) {
    return "Not available";
  }
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) {
    return "Not available";
  }
  return new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  })
    .format(parsed)
    .replace(/\s+(AM|PM)$/i, "\u00A0$1");
}

function getOverallStatusMeta(
  status: OverallSystemStatus | undefined,
  isLoading: boolean,
): { label: string; variant: BadgeVariant } {
  if (isLoading && !status) {
    return { label: "Checking…", variant: "outline" };
  }
  switch (status) {
    case "healthy":
      return { label: "All Systems Healthy", variant: "success" };
    case "degraded":
      return { label: "System Degraded", variant: "warning" };
    case "offline":
      return { label: "Offline", variant: "warning" };
    case "unavailable":
    default:
      return { label: "Backend Unavailable", variant: "error" };
  }
}

function getServiceBadge(
  state: ServiceCheckState | undefined,
  isLoading: boolean,
  healthyLabel: string,
): { label: string; variant: BadgeVariant } {
  if (isLoading && !state) {
    return { label: "Checking", variant: "outline" };
  }
  switch (state) {
    case "healthy":
      return { label: healthyLabel, variant: "success" };
    case "degraded":
      return { label: "Degraded", variant: "warning" };
    case "offline":
      return { label: "Offline", variant: "warning" };
    case "unavailable":
    default:
      return { label: "Unavailable", variant: "error" };
  }
}

function formatIntervalLabel(intervalMs: number, isOnline: boolean, isVisible: boolean): string {
  if (!isOnline) {
    return "Paused (offline)";
  }
  if (!isVisible) {
    return "Paused (tab hidden)";
  }
  const seconds = Math.round(intervalMs / 1000);
  if (seconds >= 60 && seconds % 60 === 0) {
    const minutes = seconds / 60;
    return `Every ${minutes} ${minutes === 1 ? "minute" : "minutes"}`;
  }
  return `Every ${seconds}s`;
}

export function OverviewPage({
  healthApi,
  channelsApi,
  jobsApi,
  pollIntervalMs,
}: OverviewPageProps = {}) {
  const { user, session } = useAuth();
  const {
    snapshot,
    isLoading,
    isRefreshing,
    isOnline,
    isVisible,
    lastSuccessfulCheckAt,
    pollIntervalMs: effectiveIntervalMs,
    refresh,
  } = useSystemHealth({
    api: healthApi,
    pollIntervalMs,
  });

  const {
    selectedChannelId,
    selectedChannel,
    channels,
    statusCounts,
    totalChannelsCount,
    hasMoreChannels,
    isLoading: isChannelsLoading,
    isLoadingMore,
    isError: isChannelsError,
    errorMessage: channelsErrorMessage,
    selectionNotice,
    selectChannel,
    clearSelectionNotice,
    loadMoreChannels,
    refreshChannels,
  } = useActiveChannel();

  // Fetch schedule & execution readiness ONLY for the single selected channel (no N+1 calls).
  const selectedScheduleQuery = useChannelSchedulePreview(
    selectedChannelId ?? undefined,
    Boolean(selectedChannelId),
    channelsApi,
  );

  // Passive owner-scoped background queue & worker summary (no continuous idle polling on Overview).
  const jobsSummaryQuery = useJobsSummary(selectedChannelId, {
    api: jobsApi,
    backgroundPollDefault: true,
  });
  const jobsSummary =
    jobsSummaryQuery.data && jobsSummaryQuery.data.scope.channel_id === selectedChannelId
      ? jobsSummaryQuery.data
      : undefined;
  const workerFleetMeta = classifyWorkerFleet(jobsSummary?.workers);

  // Guard against stale responses from an earlier channel selection.
  const selectedSchedule =
    selectedScheduleQuery.data && selectedScheduleQuery.data.channel_id === selectedChannelId
      ? selectedScheduleQuery.data
      : null;

  const overallMeta = getOverallStatusMeta(snapshot?.overallStatus, isLoading);
  const apiBadge = getServiceBadge(snapshot?.apiStatus, isLoading, "Healthy");
  const dbBadge = getServiceBadge(snapshot?.databaseStatus, isLoading, "Connected");

  const apiValue =
    snapshot?.apiStatus === "healthy"
      ? "Operational"
      : snapshot?.apiStatus === "offline"
        ? "Offline"
        : snapshot?.apiStatus === "degraded"
          ? "Degraded"
          : "Unavailable";

  const dbValue =
    snapshot?.databaseStatus === "healthy"
      ? "Connected"
      : snapshot?.databaseStatus === "offline"
        ? "Offline"
        : snapshot?.databaseDetail === "not_configured"
          ? "Not configured"
          : "Unavailable";

  const recoveryCodesCount = user?.remaining_recovery_codes ?? 0;
  const lowRecoveryCodes = recoveryCodesCount <= 2;
  const browserTimezone = getBrowserTimezoneName();

  // Workspace aggregates computed defensively from loaded channel summaries (zero N+1 queries).
  // Any missing or non-finite numeric field yields `null` ("Unavailable") rather than `NaN` or fabricated 0.
  const nonArchivedChannels = channels.filter((c) => c.status !== "archived");
  const workspaceDailyTargetSum = nonArchivedChannels.reduce<number | null>((acc, ch) => {
    if (acc === null) return null;
    const dailyTarget = toFiniteNonNegativeInt(ch.daily_target);
    return dailyTarget === null ? null : acc + dailyTarget;
  }, 0);
  const workspaceDestinations = nonArchivedChannels.reduce<{
    total: number;
    active: number;
    pending: number;
  } | null>(
    (acc, ch) => {
      if (acc === null) return null;
      const summary = ch.destination_summary as Partial<typeof ch.destination_summary> | undefined;
      const total = toFiniteNonNegativeInt(summary?.total);
      const active = toFiniteNonNegativeInt(summary?.active);
      const pending = toFiniteNonNegativeInt(summary?.pending);
      if (total === null || active === null || pending === null) {
        return null;
      }
      return {
        total: acc.total + total,
        active: acc.active + active,
        pending: acc.pending + pending,
      };
    },
    { total: 0, active: 0, pending: 0 },
  );
  const workspaceInactiveDestinations =
    workspaceDestinations !== null
      ? Math.max(
          0,
          workspaceDestinations.total -
            workspaceDestinations.active -
            workspaceDestinations.pending,
        )
      : 0;

  const isQueueSnapshotStale = Boolean(jobsSummary) && (jobsSummaryQuery.isError || !isOnline);
  const isHealthDegradedWhileQueueCached =
    Boolean(jobsSummary) &&
    !isQueueSnapshotStale &&
    (snapshot?.overallStatus === "unavailable" || snapshot?.overallStatus === "degraded");

  const selectedReadiness = selectedSchedule?.execution_readiness ?? null;
  const selectedStatusMeta = selectedChannel ? CHANNEL_STATUS_META[selectedChannel.status] : null;
  const isSelectedArchived = selectedChannel?.status === "archived";

  async function handleRefreshAll() {
    await refresh();
    if (isOnline) {
      await Promise.all([
        refreshChannels(),
        jobsSummaryQuery.refetch(),
        selectedChannelId ? selectedScheduleQuery.refetch() : Promise.resolve(),
      ]);
    }
  }

  return (
    <PageContainer
      title="Overview"
      description="Live system health, administrator security posture, and channel readiness."
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant={overallMeta.variant} aria-live="polite">
            {overallMeta.label}
          </Badge>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={!isOnline || isRefreshing}
            aria-label="Refresh system health"
            onClick={() => {
              void handleRefreshAll();
            }}
            className="min-h-[40px]"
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
      {/* Selection fallback notice if a previously selected channel disappeared */}
      {selectionNotice && (
        <div
          role="status"
          aria-live="polite"
          className="flex items-center justify-between gap-2 rounded-xl border border-[var(--vf-info-border)] bg-[var(--vf-info-bg)] px-3.5 py-2.5 text-xs text-[var(--vf-info-fg)]"
        >
          <span>{selectionNotice}</span>
          <button
            type="button"
            aria-label="Dismiss selection notice"
            onClick={clearSelectionNotice}
            className="inline-flex h-6 w-6 shrink-0 cursor-pointer items-center justify-center rounded-md hover:bg-black/10"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      )}

      {/* Contextual operational alerts for offline, degraded, or unavailable states */}
      {snapshot?.overallStatus === "offline" && (
        <Alert variant="warning" title="Browser offline">
          <div className="flex items-center gap-2">
            <WifiOff className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>
              {snapshot.errorMessage ??
                "You are currently offline. Health monitoring resumes automatically once reconnected."}
            </span>
          </div>
        </Alert>
      )}

      {snapshot?.overallStatus === "degraded" && (
        <Alert variant="warning" title="Database readiness degraded">
          {snapshot.errorMessage ??
            "The API service is reachable, but database connectivity could not be confirmed."}
        </Alert>
      )}

      {snapshot?.overallStatus === "unavailable" && (
        <Alert variant="error" title="Backend service unavailable">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <span>
              {snapshot.errorMessage ??
                "Unable to reach the ViralFlow backend. Verify the service is running and try again."}
            </span>
            <Button
              type="button"
              variant="secondary"
              size="sm"
              disabled={!isOnline || isRefreshing}
              onClick={() => {
                void handleRefreshAll();
              }}
            >
              Try again
            </Button>
          </div>
        </Alert>
      )}

      {/* Primary real-time system health & account summary cards */}
      <section
        aria-label="System and security status"
        className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4"
      >
        <Card>
          <CardHeader className="pb-2">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-2 text-xs font-medium text-foreground-secondary">
                <Server className="h-4 w-4 text-accent" aria-hidden="true" />
                <span>API Service</span>
              </span>
              <Badge variant={apiBadge.variant}>{apiBadge.label}</Badge>
            </div>
          </CardHeader>
          <CardContent className="space-y-1">
            {isLoading && !snapshot ? (
              <div className="space-y-2 py-1" aria-busy="true">
                <Skeleton className="h-6 w-28" />
                <Skeleton className="h-3.5 w-36" />
              </div>
            ) : (
              <>
                <p className="font-display text-xl font-semibold tracking-tight text-foreground">
                  {apiValue}
                </p>
                <p className="truncate text-xs text-foreground-muted">
                  {snapshot?.serviceName && snapshot?.serviceVersion
                    ? `${snapshot.serviceName} · v${snapshot.serviceVersion}`
                    : "Liveness probe status"}
                </p>
              </>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-2 text-xs font-medium text-foreground-secondary">
                <Database className="h-4 w-4 text-accent" aria-hidden="true" />
                <span>Database</span>
              </span>
              <Badge variant={dbBadge.variant}>{dbBadge.label}</Badge>
            </div>
          </CardHeader>
          <CardContent className="space-y-1">
            {isLoading && !snapshot ? (
              <div className="space-y-2 py-1" aria-busy="true">
                <Skeleton className="h-6 w-28" />
                <Skeleton className="h-3.5 w-36" />
              </div>
            ) : (
              <>
                <p className="font-display text-xl font-semibold tracking-tight text-foreground">
                  {dbValue}
                </p>
                <p className="truncate text-xs text-foreground-muted">
                  {snapshot?.databaseStatus === "healthy"
                    ? "PostgreSQL readiness verified"
                    : "PostgreSQL readiness check"}
                </p>
              </>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-2 text-xs font-medium text-foreground-secondary">
                <ShieldCheck className="h-4 w-4 text-accent" aria-hidden="true" />
                <span>Administrator</span>
              </span>
              <Badge variant={user?.mfa_enabled ? "success" : "warning"}>
                {user?.mfa_enabled ? "MFA Active" : "MFA Required"}
              </Badge>
            </div>
          </CardHeader>
          <CardContent className="space-y-1">
            <p
              title={user?.email ?? undefined}
              tabIndex={user?.email ? 0 : undefined}
              aria-label={user?.email ? `Administrator email: ${user.email}` : undefined}
              className="truncate rounded-sm font-display text-lg font-semibold tracking-tight text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
            >
              {user?.email ?? "Authenticated"}
            </p>
            <p
              className={
                lowRecoveryCodes
                  ? "text-xs font-medium text-[var(--vf-warning-fg)]"
                  : "text-xs text-foreground-muted"
              }
            >
              {recoveryCodesCount} recovery {recoveryCodesCount === 1 ? "code" : "codes"} remaining
            </p>
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-2 text-xs font-medium text-foreground-secondary">
                <MonitorSmartphone className="h-4 w-4 text-accent" aria-hidden="true" />
                <span>Current Device</span>
              </span>
              <Badge variant="accent">Active</Badge>
            </div>
          </CardHeader>
          <CardContent className="space-y-1">
            <p className="truncate font-display text-lg font-semibold tracking-tight text-foreground">
              {session?.device_label ?? "Current browser"}
            </p>
            <p className="truncate text-xs text-foreground-muted">
              Idle timeout ({browserTimezone}): {formatTimestamp(session?.idle_expires_at)}
            </p>
          </CardContent>
        </Card>
      </section>

      {/* Live Channels & Publishing Readiness + Monitoring & Session */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-3">
        <div className="space-y-5 lg:col-span-2">
          {/* Selected-Channel Overview Mode */}
          {selectedChannelId && selectedChannel ? (
            <Card>
              <CardHeader>
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="flex min-w-0 items-center gap-3">
                    <span
                      aria-hidden="true"
                      className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl border border-accent/30 bg-accent-surface font-display text-sm font-bold text-accent"
                    >
                      {getChannelInitials(selectedChannel.display_name)}
                    </span>
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <CardTitle className="truncate">{selectedChannel.display_name}</CardTitle>
                        {selectedStatusMeta && (
                          <Badge variant={selectedStatusMeta.variant}>
                            {selectedStatusMeta.label}
                          </Badge>
                        )}
                      </div>
                      <CardDescription className="truncate font-mono text-xs">
                        /{selectedChannel.slug} · {selectedChannel.timezone}
                      </CardDescription>
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      onClick={() => selectChannel(null)}
                      className="min-h-[36px] text-xs"
                    >
                      <Layers className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>All Channels</span>
                    </Button>
                    <Link
                      to={channelDetailPath(selectedChannel.id)}
                      className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-border bg-surface-secondary px-3 text-xs font-medium text-foreground hover:bg-accent-surface hover:text-accent"
                    >
                      <span>Details</span>
                      <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
                    </Link>
                    {!isSelectedArchived && (
                      <Link
                        to={channelEditPath(selectedChannel.id)}
                        className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg bg-primary px-3 text-xs font-medium text-primary-foreground hover:bg-primary-hover"
                      >
                        <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>Edit setup</span>
                      </Link>
                    )}
                  </div>
                </div>
              </CardHeader>
              <CardContent className="space-y-4">
                {isSelectedArchived && (
                  <Alert variant="warning" title="Archived channel">
                    This channel is archived and cannot generate or publish videos. Reactivate it
                    from channel details before editing.
                  </Alert>
                )}

                {selectedScheduleQuery.isError &&
                  !isAuthFailureError(selectedScheduleQuery.error) && (
                    <Alert variant="error" title="Could not load channel schedule and readiness">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span>{formatChannelMutationError(selectedScheduleQuery.error)}</span>
                        <Button
                          type="button"
                          size="sm"
                          variant="secondary"
                          onClick={() => void selectedScheduleQuery.refetch()}
                        >
                          Retry
                        </Button>
                      </div>
                    </Alert>
                  )}

                {/* 4 Selected-Channel Summary Tiles */}
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div className="rounded-xl border border-border bg-surface-secondary/50 p-3.5">
                    <p className="text-[11px] font-medium uppercase tracking-wide text-foreground-muted">
                      Daily video quotas
                    </p>
                    <p className="mt-1 font-display text-lg font-semibold text-foreground">
                      {(() => {
                        const target = toFiniteNonNegativeInt(
                          selectedSchedule?.daily_target ?? selectedChannel.daily_target,
                        );
                        const genLimit = toFiniteNonNegativeInt(
                          selectedSchedule?.daily_generation_limit,
                        );
                        if (target === null) {
                          return "Unavailable";
                        }
                        return genLimit !== null
                          ? `${target} target · ${genLimit} max/day`
                          : `${target} target / day`;
                      })()}
                    </p>
                    <p className="mt-0.5 text-xs text-foreground-secondary">
                      Evaluated in {selectedChannel.timezone}
                    </p>
                  </div>

                  <div className="rounded-xl border border-border bg-surface-secondary/50 p-3.5">
                    <p className="text-[11px] font-medium uppercase tracking-wide text-foreground-muted">
                      Automation &amp; approval
                    </p>
                    <p className="mt-1 font-display text-lg font-semibold text-foreground">
                      {AUTOMATION_MODE_LABELS[selectedChannel.automation_mode]}
                    </p>
                    <p className="mt-0.5 text-xs text-foreground-secondary">
                      {selectedChannel.auto_publish
                        ? "Auto-publish configured (awaiting connected platforms & workers)"
                        : "Manual approval required before publishing"}
                    </p>
                  </div>

                  <div className="rounded-xl border border-border bg-surface-secondary/50 p-3.5">
                    <p className="text-[11px] font-medium uppercase tracking-wide text-foreground-muted">
                      Publishing destinations
                    </p>
                    <div className="mt-2">
                      <DestinationReadinessRow summary={selectedChannel.destination_summary} />
                    </div>
                    <p className="mt-1.5 text-xs text-foreground-secondary">
                      {selectedReadiness
                        ? formatDestinationBreakdown(
                            selectedReadiness.connected_destinations,
                            selectedReadiness.pending_authorization_destinations,
                            selectedChannel.destination_summary.total,
                          )
                        : formatDestinationBreakdown(
                            selectedChannel.destination_summary.active,
                            selectedChannel.destination_summary.pending,
                            selectedChannel.destination_summary.total,
                          )}
                    </p>
                  </div>

                  <div className="rounded-xl border border-border bg-surface-secondary/50 p-3.5">
                    <p className="text-[11px] font-medium uppercase tracking-wide text-foreground-muted">
                      Execution readiness
                    </p>
                    <div className="mt-1.5 flex flex-wrap items-center gap-2">
                      <Badge
                        variant={selectedReadiness?.can_auto_generate_now ? "success" : "warning"}
                      >
                        {selectedReadiness?.can_auto_generate_now
                          ? "Generation ready"
                          : "Generation inactive"}
                      </Badge>
                      <Badge
                        variant={selectedReadiness?.can_auto_publish_now ? "success" : "warning"}
                      >
                        {selectedReadiness?.can_auto_publish_now
                          ? "Publishing ready"
                          : "Not publishing live"}
                      </Badge>
                    </div>
                    <p className="mt-1.5 text-xs text-foreground-secondary">
                      {selectedReadiness
                        ? `${selectedReadiness.active_schedule_slots} active weekly slot${selectedReadiness.active_schedule_slots === 1 ? "" : "s"}`
                        : "Checking schedule & readiness…"}
                    </p>
                  </div>
                </div>

                {/* Upcoming Scheduled Slots */}
                <div className="rounded-xl border border-border bg-background p-3.5">
                  <div className="mb-2 flex items-center justify-between gap-2">
                    <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-foreground">
                      <CalendarClock className="h-4 w-4 text-accent" aria-hidden="true" />
                      <span>Upcoming scheduled slots</span>
                    </span>
                    <span className="font-mono text-[11px] text-foreground-muted">
                      Channel local: {selectedChannel.timezone}
                    </span>
                  </div>
                  {selectedScheduleQuery.isLoading && !selectedSchedule ? (
                    <Skeleton className="h-10 w-full rounded-lg" />
                  ) : selectedSchedule && selectedSchedule.next_scheduled_previews.length > 0 ? (
                    <ul className="divide-y divide-border/70">
                      {selectedSchedule.next_scheduled_previews.slice(0, 3).map((preview) => (
                        <li
                          key={`${preview.scheduled_utc}-${preview.day_of_week}-${preview.slot_time_local}`}
                          className="flex flex-wrap items-center justify-between gap-2 py-2 text-xs"
                        >
                          <span className="flex flex-wrap items-center gap-2">
                            <Badge variant="outline">
                              {WEEKDAY_SHORT_LABELS[preview.day_of_week] ??
                                `Day ${preview.day_of_week}`}
                            </Badge>
                            <span className="font-mono font-medium text-foreground">
                              {preview.slot_time_local}
                            </span>
                            <span className="text-[11px] text-foreground-muted">
                              (channel local)
                            </span>
                            {preview.dst_adjustment !== "none" && (
                              <Badge variant="warning">
                                {preview.dst_adjustment === "spring_forward_shifted"
                                  ? "DST shifted"
                                  : "DST 1st"}
                              </Badge>
                            )}
                          </span>
                          <span className="font-mono text-foreground-muted">
                            {formatUtcInstant(preview.scheduled_utc)}
                          </span>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="text-xs text-foreground-muted">
                      No upcoming publishing slots scheduled yet. Configure slots in the channel
                      setup wizard.
                    </p>
                  )}
                </div>

                {/* Server Blocking Reasons */}
                {selectedReadiness && selectedReadiness.blocking_reasons.length > 0 && (
                  <div className="space-y-2 rounded-xl border border-border bg-surface-secondary/35 p-3.5">
                    <p className="text-xs font-semibold text-foreground">
                      Current blocking reasons ({selectedReadiness.blocking_reasons.length})
                    </p>
                    <ul className="space-y-1.5 text-xs text-foreground-secondary">
                      {selectedReadiness.blocking_reasons.map((reason) => (
                        <li key={reason} className="flex items-start gap-2">
                          <AlertTriangle
                            className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--vf-warning-fg)]"
                            aria-hidden="true"
                          />
                          <span>{formatBlockingReason(reason)}</span>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </CardContent>
            </Card>
          ) : (
            /* Workspace-Wide Overview Mode (All Channels) */
            <Card>
              <CardHeader>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <CardTitle>Channels &amp; Publishing Readiness</CardTitle>
                    <CardDescription>
                      {totalChannelsCount > 0
                        ? "Live overview of your editorial brands, daily targets, and platform readiness."
                        : "No channels are configured yet. Create your first brand channel to configure schedules and platforms."}
                    </CardDescription>
                  </div>
                  <Badge variant={totalChannelsCount > 0 ? "accent" : "default"}>
                    {totalChannelsCount} {totalChannelsCount === 1 ? "channel" : "channels"}
                  </Badge>
                </div>
              </CardHeader>
              <CardContent className="space-y-4">
                {isChannelsError && (
                  <Alert variant="error" title="Could not load channel summary">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span>{channelsErrorMessage}</span>
                      <Button
                        type="button"
                        size="sm"
                        variant="secondary"
                        disabled={!isOnline}
                        onClick={() => void refreshChannels()}
                      >
                        Retry
                      </Button>
                    </div>
                  </Alert>
                )}

                {isChannelsLoading && channels.length === 0 ? (
                  <div className="space-y-3" aria-busy="true">
                    <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                      <Skeleton className="h-16 rounded-xl" />
                      <Skeleton className="h-16 rounded-xl" />
                      <Skeleton className="h-16 rounded-xl" />
                      <Skeleton className="h-16 rounded-xl" />
                    </div>
                    <Skeleton className="h-24 rounded-xl" />
                  </div>
                ) : totalChannelsCount === 0 ? (
                  <>
                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                      <div className="rounded-xl border border-border bg-surface-secondary/70 p-4">
                        <div className="mb-2 inline-flex h-9 w-9 items-center justify-center rounded-lg bg-accent-surface text-accent">
                          <Tv className="h-4 w-4" aria-hidden="true" />
                        </div>
                        <p className="text-sm font-semibold text-foreground">Editorial Channels</p>
                        <p className="mt-1 text-xs leading-relaxed text-foreground-secondary">
                          Create independent channels with dedicated audiences, content niches,
                          short-form styles, and YouTube Shorts / Facebook Reels defaults.
                        </p>
                      </div>

                      <div className="rounded-xl border border-border bg-surface-secondary/70 p-4">
                        <div className="mb-2 inline-flex h-9 w-9 items-center justify-center rounded-lg bg-accent-surface text-accent">
                          <CalendarClock className="h-4 w-4" aria-hidden="true" />
                        </div>
                        <p className="text-sm font-semibold text-foreground">
                          Publishing Readiness
                        </p>
                        <p className="mt-1 text-xs leading-relaxed text-foreground-secondary">
                          Weekly schedules and destination readiness summaries appear here once you
                          configure a channel. Live publishing remains inactive until connected.
                        </p>
                      </div>
                    </div>

                    <div className="flex flex-wrap gap-3 pt-1">
                      <Link
                        to={ROUTES.CHANNEL_NEW}
                        className="inline-flex min-h-[44px] items-center gap-2 rounded-lg bg-primary px-4 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                      >
                        <Plus className="h-4 w-4" aria-hidden="true" />
                        <span>Create Channel</span>
                      </Link>
                      <Link
                        to={ROUTES.CHANNELS}
                        className="inline-flex min-h-[44px] items-center gap-2 rounded-lg border border-border bg-surface-secondary px-4 text-sm font-medium text-foreground transition-colors hover:bg-accent-surface hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                      >
                        <Tv className="h-4 w-4" aria-hidden="true" />
                        <span>Manage Channels</span>
                      </Link>
                      <Link
                        to={ROUTES.SESSIONS}
                        className="inline-flex min-h-[44px] items-center gap-2 rounded-lg border border-border bg-surface-secondary px-4 text-sm font-medium text-foreground transition-colors hover:bg-accent-surface hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                      >
                        <ShieldCheck className="h-4 w-4" aria-hidden="true" />
                        <span>Manage Sessions</span>
                      </Link>
                    </div>
                  </>
                ) : (
                  <>
                    {/* Lifecycle status breakdown */}
                    <div
                      aria-label="Channel lifecycle counts"
                      className="grid grid-cols-2 gap-3 sm:grid-cols-4"
                    >
                      {[
                        {
                          label: "Active",
                          count: statusCounts.active,
                          variant: "success" as const,
                        },
                        { label: "Draft", count: statusCounts.draft, variant: "default" as const },
                        {
                          label: "Paused",
                          count: statusCounts.paused,
                          variant: "warning" as const,
                        },
                        {
                          label: "Archived",
                          count: statusCounts.archived,
                          variant: "error" as const,
                        },
                      ].map((item) => (
                        <div
                          key={item.label}
                          className="rounded-xl border border-border bg-surface-secondary/50 p-3"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-xs text-foreground-muted">{item.label}</span>
                            <Badge variant={item.variant}>{item.count}</Badge>
                          </div>
                          <p className="mt-1 font-display text-xl font-semibold text-foreground">
                            {item.count}
                          </p>
                        </div>
                      ))}
                    </div>

                    {/* Workspace quotas & platform readiness */}
                    {hasMoreChannels && (
                      <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--vf-info-border)] bg-[var(--vf-info-bg)] px-3.5 py-2.5 text-xs text-[var(--vf-info-fg)]">
                        <span>
                          Status counts above cover all {totalChannelsCount} channels. Daily target
                          and destination summaries below reflect the {channels.length} loaded
                          channels.
                        </span>
                        <Button
                          type="button"
                          size="sm"
                          variant="secondary"
                          disabled={isLoadingMore}
                          onClick={() => void loadMoreChannels()}
                          className="h-8 text-xs"
                        >
                          {isLoadingMore ? "Loading…" : "Load more channels"}
                        </Button>
                      </div>
                    )}

                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                      <div className="rounded-xl border border-border bg-background p-3.5">
                        <div className="flex items-center justify-between gap-2">
                          <span className="flex items-center gap-2 text-xs font-semibold text-foreground">
                            <Bot className="h-4 w-4 text-accent" aria-hidden="true" />
                            <span>
                              {hasMoreChannels
                                ? "Daily target (loaded channels)"
                                : "Configured daily target"}
                            </span>
                          </span>
                          {hasMoreChannels && (
                            <Badge variant="outline">
                              {channels.length} of {totalChannelsCount}
                            </Badge>
                          )}
                        </div>
                        <p className="mt-1.5 font-display text-lg font-semibold text-foreground">
                          {workspaceDailyTargetSum !== null
                            ? `${workspaceDailyTargetSum} video${workspaceDailyTargetSum === 1 ? "" : "s"} / day`
                            : "Unavailable"}
                        </p>
                        <p className="mt-0.5 text-xs text-foreground-secondary">
                          {workspaceDailyTargetSum !== null
                            ? `Across ${nonArchivedChannels.length} loaded non-archived channel${nonArchivedChannels.length === 1 ? "" : "s"}. Automated generation and live publishing remain disabled until configured per channel.`
                            : "Daily video target summary could not be verified from the API response."}
                        </p>
                      </div>

                      <div className="rounded-xl border border-border bg-background p-3.5">
                        <div className="flex items-center justify-between gap-2">
                          <span className="flex items-center gap-2 text-xs font-semibold text-foreground">
                            {workspaceDestinations && workspaceDestinations.active > 0 ? (
                              <CheckCircle2
                                className="h-4 w-4 text-[var(--vf-success-fg)]"
                                aria-hidden="true"
                              />
                            ) : (
                              <XCircle
                                className="h-4 w-4 text-foreground-muted"
                                aria-hidden="true"
                              />
                            )}
                            <span>
                              {hasMoreChannels
                                ? "Destinations (loaded channels)"
                                : "Publishing destinations"}
                            </span>
                          </span>
                          {hasMoreChannels && (
                            <Badge variant="outline">
                              {channels.length} of {totalChannelsCount}
                            </Badge>
                          )}
                        </div>
                        <p className="mt-1.5 font-display text-lg font-semibold text-foreground">
                          {workspaceDestinations
                            ? formatDestinationBreakdown(
                                workspaceDestinations.active,
                                workspaceDestinations.pending,
                                workspaceDestinations.total,
                              )
                            : "Unavailable"}
                        </p>
                        <p className="mt-0.5 text-xs text-foreground-secondary">
                          {workspaceDestinations ? (
                            <>
                              {workspaceDestinations.total} total across{" "}
                              {hasMoreChannels ? "loaded channels" : "workspace"}
                              {workspaceInactiveDestinations > 0
                                ? ` (${workspaceInactiveDestinations} disabled or disconnected)`
                                : ""}
                              . OAuth authorization is not enabled yet.
                            </>
                          ) : (
                            "Destination counts could not be verified from the API response."
                          )}
                        </p>
                      </div>
                    </div>

                    {/* Quick channel switcher cards */}
                    {nonArchivedChannels.length > 0 && (
                      <div className="space-y-2">
                        <p className="text-xs font-semibold uppercase tracking-wide text-foreground-muted">
                          Channels (select for detailed readiness)
                        </p>
                        <ul className="divide-y divide-border/70 rounded-xl border border-border bg-background">
                          {nonArchivedChannels.slice(0, 4).map((ch) => {
                            const st = CHANNEL_STATUS_META[ch.status];
                            return (
                              <li
                                key={ch.id}
                                className="flex flex-wrap items-center justify-between gap-2.5 px-3.5 py-2.5"
                              >
                                <button
                                  type="button"
                                  onClick={() => selectChannel(ch.id)}
                                  className="flex min-w-0 flex-1 cursor-pointer items-center gap-2.5 text-left hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                                >
                                  <span
                                    aria-hidden="true"
                                    className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-border bg-surface-secondary font-display text-xs font-bold text-accent"
                                  >
                                    {getChannelInitials(ch.display_name)}
                                  </span>
                                  <div className="min-w-0">
                                    <div className="flex flex-wrap items-center gap-1.5">
                                      <span className="truncate text-sm font-semibold text-foreground">
                                        {ch.display_name}
                                      </span>
                                      <Badge variant={st.variant}>{st.label}</Badge>
                                    </div>
                                    <p className="truncate text-[11px] text-foreground-muted">
                                      {(() => {
                                        const dailyTarget = toFiniteNonNegativeInt(ch.daily_target);
                                        return dailyTarget !== null
                                          ? `${dailyTarget}/day`
                                          : "Target unavailable";
                                      })()}{" "}
                                      · {AUTOMATION_MODE_LABELS[ch.automation_mode]} · {ch.timezone}
                                    </p>
                                  </div>
                                </button>
                                <DestinationReadinessRow summary={ch.destination_summary} />
                              </li>
                            );
                          })}
                        </ul>
                      </div>
                    )}

                    <div className="flex flex-wrap gap-3 pt-1">
                      <Link
                        to={ROUTES.CHANNEL_NEW}
                        className="inline-flex min-h-[44px] items-center gap-2 rounded-lg bg-primary px-4 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                      >
                        <Plus className="h-4 w-4" aria-hidden="true" />
                        <span>Create Channel</span>
                      </Link>
                      <Link
                        to={ROUTES.CHANNELS}
                        className="inline-flex min-h-[44px] items-center gap-2 rounded-lg border border-border bg-surface-secondary px-4 text-sm font-medium text-foreground transition-colors hover:bg-accent-surface hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                      >
                        <Tv className="h-4 w-4" aria-hidden="true" />
                        <span>Manage Channels</span>
                      </Link>
                    </div>
                  </>
                )}
              </CardContent>
            </Card>
          )}
        </div>

        <div className="space-y-4">
          <Card aria-label="Background queue and worker status" className="h-fit">
            <CardHeader className="pb-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <ListChecks className="h-4 w-4 text-accent" aria-hidden="true" />
                  <CardTitle>Background Queue &amp; Workers</CardTitle>
                </div>
                <Link
                  to={ROUTES.JOBS}
                  className="inline-flex min-h-[36px] items-center gap-1 text-xs font-medium text-accent hover:underline"
                >
                  <span>Open Jobs</span>
                  <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
                </Link>
              </div>
              <CardDescription>
                {selectedChannel
                  ? `Queue status for ${selectedChannel.display_name} and platform worker availability.`
                  : "Workspace-wide background queue counts and AI worker availability."}
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
              {jobsSummaryQuery.isLoading && !jobsSummary ? (
                <div className="space-y-2.5" aria-busy="true">
                  <div className="grid grid-cols-3 gap-2">
                    <Skeleton className="h-14 rounded-xl" />
                    <Skeleton className="h-14 rounded-xl" />
                    <Skeleton className="h-14 rounded-xl" />
                  </div>
                  <Skeleton className="h-10 w-full rounded-xl" />
                </div>
              ) : jobsSummaryQuery.isError && !jobsSummary ? (
                <Alert variant="warning" title="Queue status unavailable">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span>
                      {formatJobApiError(
                        jobsSummaryQuery.error,
                        "Unable to load background queue summary.",
                      )}
                    </span>
                    <Button
                      type="button"
                      size="sm"
                      variant="secondary"
                      disabled={!isOnline || jobsSummaryQuery.isFetching}
                      onClick={() => void jobsSummaryQuery.refetch()}
                      className="h-8 text-xs"
                    >
                      Retry
                    </Button>
                  </div>
                </Alert>
              ) : (
                <>
                  {isQueueSnapshotStale && (
                    <div
                      role="status"
                      className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--vf-warning-border)] bg-[var(--vf-warning-bg)] px-2.5 py-2 text-[11px] text-[var(--vf-warning-fg)]"
                    >
                      <span>
                        {!isOnline
                          ? "Showing last known queue snapshot while offline."
                          : "Showing last known queue snapshot — live refresh failed."}
                      </span>
                      {isOnline && (
                        <button
                          type="button"
                          onClick={() => void jobsSummaryQuery.refetch()}
                          className="cursor-pointer font-semibold underline underline-offset-2"
                        >
                          Retry
                        </button>
                      )}
                    </div>
                  )}

                  {isHealthDegradedWhileQueueCached && (
                    <div
                      role="status"
                      className="rounded-lg border border-[var(--vf-info-border)] bg-[var(--vf-info-bg)] px-2.5 py-2 text-[11px] text-[var(--vf-info-fg)]"
                    >
                      Queue data was last fetched independently at{" "}
                      <time
                        dateTime={jobsSummary?.observed_at}
                        title={formatJobTimestampUtc(jobsSummary?.observed_at)}
                        className="font-medium whitespace-nowrap"
                      >
                        {formatJobTimestampCompact(jobsSummary?.observed_at)}
                      </time>
                      . Refresh after health probes recover.
                    </div>
                  )}

                  <div className="grid grid-cols-3 gap-2">
                    <div className="rounded-xl border border-border bg-surface-secondary/50 p-2.5">
                      <span className="block text-[11px] text-foreground-muted">Queued</span>
                      <p className="mt-0.5 font-display text-lg font-semibold tabular-nums text-foreground">
                        {jobsSummary?.counts_by_status.queued ?? 0}
                      </p>
                    </div>
                    <div className="rounded-xl border border-border bg-surface-secondary/50 p-2.5">
                      <span className="block text-[11px] text-foreground-muted">Running</span>
                      <p className="mt-0.5 font-display text-lg font-semibold tabular-nums text-foreground">
                        {jobsSummary?.counts_by_status.running ?? 0}
                      </p>
                    </div>
                    <div className="rounded-xl border border-border bg-surface-secondary/50 p-2.5">
                      <span className="block text-[11px] text-foreground-muted">Failed</span>
                      <p className="mt-0.5 font-display text-lg font-semibold tabular-nums text-foreground">
                        {jobsSummary?.counts_by_status.failed ?? 0}
                      </p>
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-border bg-background px-3 py-2.5 text-xs">
                    <span className="inline-flex items-center gap-1.5 font-medium text-foreground">
                      <Cpu className="h-3.5 w-3.5 text-accent" aria-hidden="true" />
                      <span>Workers</span>
                    </span>
                    <div className="flex items-center gap-1.5">
                      {isQueueSnapshotStale && <Badge variant="warning">Last known</Badge>}
                      <Badge variant={workerFleetMeta.variant}>{workerFleetMeta.label}</Badge>
                    </div>
                  </div>

                  {(jobsSummary?.unclaimable_queued_count ?? 0) > 0 && (
                    <p className="rounded-lg border border-[var(--vf-warning-border)] bg-[var(--vf-warning-bg)] px-3 py-2 text-[11px] text-[var(--vf-warning-fg)]">
                      {jobsSummary?.unclaimable_queued_count}{" "}
                      {jobsSummary?.unclaimable_queued_count === 1 ? "job is" : "jobs are"} waiting
                      for an active channel or a compatible worker.
                    </p>
                  )}
                </>
              )}
            </CardContent>
          </Card>

          <Card className="h-fit">
            <CardHeader>
              <div className="flex items-center justify-between gap-2">
                <CardTitle>Monitoring &amp; Session</CardTitle>
                <Activity className="h-4 w-4 text-accent" aria-hidden="true" />
              </div>
              <CardDescription>
                Live health polling and session expiry timings (browser time: {browserTimezone}).
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
              <dl className="space-y-2.5 text-xs">
                <div className="flex items-center justify-between gap-3 border-b border-border pb-2.5">
                  <dt className="text-foreground-muted">Last healthy check</dt>
                  <dd className="text-right font-medium text-foreground">
                    {lastSuccessfulCheckAt ? (
                      <time dateTime={lastSuccessfulCheckAt}>
                        {formatTimestamp(lastSuccessfulCheckAt)}
                      </time>
                    ) : (
                      "Not checked yet"
                    )}
                  </dd>
                </div>
                <div className="flex items-center justify-between gap-3 border-b border-border pb-2.5">
                  <dt className="text-foreground-muted">Auto-refresh</dt>
                  <dd className="text-right font-medium text-foreground">
                    {formatIntervalLabel(effectiveIntervalMs, isOnline, isVisible)}
                  </dd>
                </div>
                <div className="flex items-center justify-between gap-3 border-b border-border pb-2.5">
                  <dt className="text-foreground-muted">Idle expiry</dt>
                  <dd className="text-right font-medium text-foreground">
                    {formatTimestamp(session?.idle_expires_at)}
                  </dd>
                </div>
                <div className="flex items-center justify-between gap-3">
                  <dt className="text-foreground-muted">Absolute expiry</dt>
                  <dd className="text-right font-medium text-foreground">
                    {formatTimestamp(session?.absolute_expires_at)}
                  </dd>
                </div>
              </dl>
              <p className="rounded-lg bg-surface-secondary px-3 py-2 text-[11px] leading-relaxed text-foreground-muted">
                Background health checks pause when offline or hidden and never extend your idle
                session timeout.
              </p>
            </CardContent>
          </Card>
        </div>
      </div>
    </PageContainer>
  );
}
