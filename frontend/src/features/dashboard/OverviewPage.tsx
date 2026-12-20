import {
  Activity,
  CalendarClock,
  Database,
  MonitorSmartphone,
  RefreshCw,
  Server,
  ShieldCheck,
  Tv,
  WifiOff,
} from "lucide-react";
import { Link } from "react-router";

import { ROUTES } from "@/app/routes";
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
import { useSystemHealth } from "@/features/dashboard/useSystemHealth";
import { useAuth } from "@/hooks/useAuth";
import type { HealthApiClient } from "@/services/healthApi";
import type { OverallSystemStatus, ServiceCheckState } from "@/types/health";

export interface OverviewPageProps {
  readonly healthApi?: HealthApiClient;
  readonly pollIntervalMs?: number;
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
  }).format(parsed);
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

export function OverviewPage({ healthApi, pollIntervalMs }: OverviewPageProps = {}) {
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

  return (
    <PageContainer
      title="Overview"
      description="Live system health, administrator security posture, and editorial readiness."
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
              void refresh();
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
                void refresh();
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
            <p className="truncate font-display text-lg font-semibold tracking-tight text-foreground">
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
              Idle timeout: {formatTimestamp(session?.idle_expires_at)}
            </p>
          </CardContent>
        </Card>
      </section>

      {/* Editorial readiness empty states + compact monitoring telemetry */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <CardTitle>Channels &amp; Publishing Queue</CardTitle>
                <CardDescription>
                  No channels or scheduled short-form videos are configured yet.
                </CardDescription>
              </div>
              <Badge variant="default">0 channels</Badge>
            </div>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div className="rounded-xl border border-border bg-surface-secondary/70 p-4">
                <div className="mb-2 inline-flex h-9 w-9 items-center justify-center rounded-lg bg-accent-surface text-accent">
                  <Tv className="h-4 w-4" aria-hidden="true" />
                </div>
                <p className="text-sm font-semibold text-foreground">Editorial Channels</p>
                <p className="mt-1 text-xs leading-relaxed text-foreground-secondary">
                  Configure independent channels and connect YouTube Shorts and Facebook Reels
                  publishing destinations once channel workflows are enabled.
                </p>
              </div>

              <div className="rounded-xl border border-border bg-surface-secondary/70 p-4">
                <div className="mb-2 inline-flex h-9 w-9 items-center justify-center rounded-lg bg-accent-surface text-accent">
                  <CalendarClock className="h-4 w-4" aria-hidden="true" />
                </div>
                <p className="text-sm font-semibold text-foreground">Publishing Queue</p>
                <p className="mt-1 text-xs leading-relaxed text-foreground-secondary">
                  No drafts, renders, or scheduled uploads exist yet. Upcoming content approvals and
                  release timelines will appear here automatically.
                </p>
              </div>
            </div>

            <div className="flex flex-wrap gap-3 pt-1">
              <Link
                to={ROUTES.CHANNELS}
                className="inline-flex min-h-[44px] items-center gap-2 rounded-lg bg-primary px-4 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-card"
              >
                <Tv className="h-4 w-4" aria-hidden="true" />
                <span>Explore Channels</span>
              </Link>
              <Link
                to={ROUTES.SESSIONS}
                className="inline-flex min-h-[44px] items-center gap-2 rounded-lg border border-border bg-surface-secondary px-4 text-sm font-medium text-foreground transition-colors hover:bg-accent-surface hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-card"
              >
                <ShieldCheck className="h-4 w-4" aria-hidden="true" />
                <span>Manage Sessions</span>
              </Link>
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle>Monitoring &amp; Session</CardTitle>
              <Activity className="h-4 w-4 text-accent" aria-hidden="true" />
            </div>
            <CardDescription>Live health polling and session expiry timings.</CardDescription>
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
    </PageContainer>
  );
}
