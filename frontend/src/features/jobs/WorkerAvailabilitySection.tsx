import { AlertTriangle, ChevronDown, ChevronRight, Cpu, Radio, WifiOff } from "lucide-react";
import { useId, useState } from "react";

import { Alert, Badge, Card, CardContent, Skeleton } from "@/components/ui";
import {
  classifyWorkerFleet,
  formatJobTimestampCompact,
  formatJobTimestampLocal,
  formatJobTimestampUtc,
  formatJobTypeLabel,
  getBrowserTimezoneName,
  WORKER_STATUS_META,
} from "@/features/jobs/jobFormatters";
import type { JobsOverviewSummaryResponse } from "@/types/jobs";

export interface WorkerAvailabilitySectionProps {
  readonly summary: JobsOverviewSummaryResponse | undefined;
  readonly isLoading: boolean;
  readonly isError: boolean;
  readonly isOnline: boolean;
  readonly errorMessage: string | null;
}

/**
 * Compact, truthful worker fleet availability panel for `/jobs`.
 * Removes duplicate status counts, keeps critical warnings always visible, and
 * provides an accessible disclosure control for per-worker details without exposing
 * internal worker IDs, hostnames, IPs, paths, or foreign job IDs.
 */
export function WorkerAvailabilitySection({
  summary,
  isLoading,
  isError,
  isOnline,
  errorMessage,
}: WorkerAvailabilitySectionProps) {
  const [detailsOpen, setDetailsOpen] = useState(false);
  const detailsPanelId = useId();
  const browserTz = getBrowserTimezoneName();

  if (isLoading && !summary) {
    return (
      <Card aria-label="Worker availability" aria-busy="true">
        <CardContent className="flex items-center justify-between gap-3 py-3">
          <Skeleton className="h-5 w-44" />
          <Skeleton className="h-6 w-28 rounded-full" />
        </CardContent>
      </Card>
    );
  }

  if (!isOnline && !summary) {
    return (
      <Alert variant="warning" title="Browser offline — worker status unavailable">
        <div className="flex items-center gap-2">
          <WifiOff className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>Reconnect to load current worker availability and queue counts.</span>
        </div>
      </Alert>
    );
  }

  if (isError && !summary) {
    return (
      <Alert variant="error" title="Worker status unavailable">
        {errorMessage ?? "Unable to load worker availability from the ViralFlow API."}
      </Alert>
    );
  }

  const fleet = summary?.workers;
  const classification = classifyWorkerFleet(fleet);
  const unclaimableCount = summary?.unclaimable_queued_count ?? 0;
  const workerItems = fleet?.items ?? [];
  const latestHeartbeatIso = workerItems[0]?.last_heartbeat_at ?? null;
  const isStaleSnapshot = Boolean(summary) && (isError || !isOnline);

  // Secondary breakdown omits counts already stated in the primary status badge.
  const secondaryNotes: string[] = [];
  if (fleet) {
    if (classification.condition === "online_busy") {
      secondaryNotes.push(`${fleet.idle_count} idle`);
      if (fleet.draining_count > 0) secondaryNotes.push(`${fleet.draining_count} draining`);
    } else if (classification.condition === "online_idle" && fleet.draining_count > 0) {
      secondaryNotes.push(`${fleet.draining_count} draining`);
    }
    if (fleet.stale_count > 0 && classification.condition !== "all_stale") {
      secondaryNotes.push(`${fleet.stale_count} stale`);
    }
    if (fleet.offline_count > 0 && classification.condition !== "all_offline") {
      secondaryNotes.push(`${fleet.offline_count} offline`);
    }
  }

  const showOfflineWarning =
    classification.condition === "none_registered" ||
    classification.condition === "all_stale" ||
    classification.condition === "all_offline";

  return (
    <Card aria-label="Worker availability">
      <CardContent className="space-y-2.5 py-3">
        {/* Compact single-row availability summary */}
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <span className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-accent-surface text-accent">
              <Cpu className="h-4 w-4" aria-hidden="true" />
            </span>
            <h2 className="font-display text-sm font-semibold text-foreground">AI Worker Fleet</h2>
            <Badge variant={classification.variant}>{classification.label}</Badge>
            {isStaleSnapshot && <Badge variant="warning">Last known</Badge>}
            {secondaryNotes.length > 0 && (
              <span className="text-xs tabular-nums text-foreground-secondary">
                {secondaryNotes.join(" · ")}
              </span>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2 text-xs text-foreground-muted">
            {latestHeartbeatIso && (
              <span
                title={`Latest heartbeat (${browserTz}): ${formatJobTimestampLocal(latestHeartbeatIso)} · ${formatJobTimestampUtc(latestHeartbeatIso)}`}
                className="text-[11px]"
              >
                Heartbeat:{" "}
                <time
                  dateTime={latestHeartbeatIso}
                  className="font-medium whitespace-nowrap text-foreground-secondary"
                >
                  {formatJobTimestampCompact(latestHeartbeatIso)}
                </time>
              </span>
            )}

            {workerItems.length > 0 && (
              <button
                type="button"
                aria-expanded={detailsOpen}
                aria-controls={detailsPanelId}
                onClick={() => setDetailsOpen((prev) => !prev)}
                className="inline-flex min-h-[44px] cursor-pointer items-center gap-1 rounded-lg border border-border bg-surface-secondary/70 px-2.5 text-xs font-medium text-foreground transition-colors hover:bg-surface-secondary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] sm:min-h-[32px]"
              >
                <Radio className="h-3.5 w-3.5 text-accent" aria-hidden="true" />
                <span>{detailsOpen ? "Hide workers" : `Workers (${workerItems.length})`}</span>
                {detailsOpen ? (
                  <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
                )}
              </button>
            )}
          </div>
        </div>

        {/* Last-known cached summary notice when refresh failed or browser went offline */}
        {isStaleSnapshot && (
          <div
            role="status"
            className="flex items-start gap-2 rounded-lg border border-[var(--vf-warning-border)] bg-[var(--vf-warning-bg)] px-3 py-2 text-xs text-[var(--vf-warning-fg)]"
          >
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span>
              {!isOnline
                ? "Showing last known worker availability while offline."
                : (errorMessage ?? "Showing last known worker availability — live refresh failed.")}
            </span>
          </div>
        )}

        {/* Critical offline / stale / no-worker notice (never hidden by collapse) */}
        {showOfflineWarning && (
          <p className="text-xs leading-relaxed text-foreground-secondary">
            {classification.condition === "all_stale"
              ? `No online worker has reported within the ${fleet?.stale_threshold_seconds ?? 90}s heartbeat window. Queued jobs remain safely saved until a worker reconnects.`
              : "No online worker is currently claiming jobs. Queued jobs remain safely stored in PostgreSQL until a compatible worker comes online."}
          </p>
        )}

        {/* Concise unclaimable queue warning (always visible even when details are collapsed) */}
        {unclaimableCount > 0 && (
          <div
            role="status"
            className="flex items-start gap-2 rounded-lg border border-[var(--vf-warning-border)] bg-[var(--vf-warning-bg)] px-3 py-2 text-xs text-[var(--vf-warning-fg)]"
          >
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <p className="leading-relaxed">
              <strong className="font-semibold tabular-nums">{unclaimableCount}</strong>{" "}
              {unclaimableCount === 1 ? "job is" : "jobs are"} waiting for an active channel or a
              compatible worker.{" "}
              <span className="opacity-85">
                Check channel status and registered worker job types.
              </span>
            </p>
          </div>
        )}

        {/* Accessible collapsible per-worker details */}
        {workerItems.length > 0 && detailsOpen && (
          <div id={detailsPanelId} className="space-y-2 border-t border-border/70 pt-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-foreground-muted">
              <span className="font-medium uppercase tracking-wide">
                Registered workers ({workerItems.length})
              </span>
              {latestHeartbeatIso && (
                <span title={formatJobTimestampUtc(latestHeartbeatIso)}>
                  Latest heartbeat ({browserTz}):{" "}
                  <time
                    dateTime={latestHeartbeatIso}
                    className="font-medium whitespace-nowrap text-foreground"
                  >
                    {formatJobTimestampLocal(latestHeartbeatIso)}
                  </time>
                </span>
              )}
            </div>

            <ul className="grid grid-cols-1 gap-2 md:grid-cols-2">
              {workerItems.map((worker, index) => {
                const statusMeta = WORKER_STATUS_META[worker.status];
                return (
                  <li
                    key={`${worker.worker_name}-${worker.started_at}-${index}`}
                    className="flex flex-col gap-1.5 rounded-xl border border-border bg-surface-secondary/50 px-3 py-2.5 text-xs"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="min-w-0 truncate font-medium text-foreground">
                        {worker.worker_name}
                      </span>
                      <div className="flex flex-wrap items-center gap-1.5">
                        {worker.is_stale ? (
                          <Badge variant="warning">Stale</Badge>
                        ) : (
                          <Badge variant={worker.is_online ? statusMeta.variant : "default"}>
                            {worker.is_online ? statusMeta.label : "Offline"}
                          </Badge>
                        )}
                        <span className="text-[11px] tabular-nums text-foreground-secondary">
                          Capacity {worker.concurrency_limit}
                        </span>
                      </div>
                    </div>

                    <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-foreground-secondary">
                      <span title={formatJobTimestampUtc(worker.last_heartbeat_at)}>
                        Heartbeat:{" "}
                        <time dateTime={worker.last_heartbeat_at} className="whitespace-nowrap">
                          {formatJobTimestampLocal(worker.last_heartbeat_at)}
                        </time>
                      </span>
                      <span className="truncate">
                        {worker.supported_job_types.length > 0
                          ? worker.supported_job_types.map(formatJobTypeLabel).join(", ")
                          : "No job handlers registered"}
                      </span>
                    </div>
                  </li>
                );
              })}
            </ul>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
