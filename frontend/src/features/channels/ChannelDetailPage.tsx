import {
  Archive,
  ArrowLeft,
  CalendarClock,
  Globe2,
  Lock,
  Palette,
  Pause,
  Pencil,
  Play,
  RefreshCw,
  RotateCcw,
  Share2,
  ShieldAlert,
  Sparkles,
} from "lucide-react";
import { useState } from "react";
import { Link, useParams } from "react-router";

import { channelEditPath, ROUTES } from "@/app/routes";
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
import {
  AUTOMATION_MODE_LABELS,
  CHANNEL_STATUS_META,
  formatBlockingReason,
  formatChannelMutationError,
  formatDestinationStatusBadge,
  formatNicheLabel,
  formatPlatformLabel,
  formatShortTimestamp,
  formatUtcInstant,
  getAllowedLifecycleActions,
  getChannelInitials,
  getValidHexAccent,
  LIFECYCLE_ACTION_META,
  WEEKDAY_SHORT_LABELS,
} from "@/features/channels/channelFormatters";
import {
  ChannelLifecycleDialog,
  type PendingLifecycleConfirmation,
} from "@/features/channels/ChannelLifecycleDialog";
import {
  useChannelDetail,
  useChannelLifecycleMutation,
  useChannelSchedulePreview,
  useNicheCatalog,
} from "@/features/channels/useChannels";
import { cn } from "@/lib/cn";
import { isApiError, isAuthFailureError } from "@/services/apiError";
import { channelsApi as defaultChannelsApi, type ChannelsApiClient } from "@/services/channelsApi";
import type { ChannelLifecycleAction } from "@/types/channels";

export interface ChannelDetailPageProps {
  readonly api?: ChannelsApiClient;
}

function renderActionIcon(action: ChannelLifecycleAction) {
  switch (action) {
    case "activate":
    case "resume":
      return <Play className="h-4 w-4" aria-hidden="true" />;
    case "pause":
      return <Pause className="h-4 w-4" aria-hidden="true" />;
    case "archive":
      return <Archive className="h-4 w-4" aria-hidden="true" />;
    case "reactivate":
      return <RotateCcw className="h-4 w-4" aria-hidden="true" />;
  }
}

function stringPref(prefs: Record<string, unknown>, key: string): string | null {
  const val = prefs[key];
  return typeof val === "string" && val.trim() !== "" ? val.replace(/_/g, " ") : null;
}

function listPref(prefs: Record<string, unknown>, key: string): string[] {
  const val = prefs[key];
  if (!Array.isArray(val)) return [];
  return val.filter((item): item is string => typeof item === "string" && item.trim() !== "");
}

export function ChannelDetailPage({ api = defaultChannelsApi }: ChannelDetailPageProps) {
  const { channelId } = useParams<{ channelId: string }>();
  const [pendingAction, setPendingAction] = useState<PendingLifecycleConfirmation | null>(null);
  const [feedbackSuccess, setFeedbackSuccess] = useState<string | null>(null);
  const [feedbackError, setFeedbackError] = useState<string | null>(null);

  const detailQuery = useChannelDetail(channelId, api);
  const scheduleQuery = useChannelSchedulePreview(channelId, detailQuery.isSuccess, api);
  const nicheCatalogQuery = useNicheCatalog(api);
  const lifecycleMutation = useChannelLifecycleMutation(api);

  const channel = detailQuery.data;
  const nicheCatalog = nicheCatalogQuery.data?.niches ?? [];

  async function handleConfirmLifecycle(reason?: string) {
    if (!pendingAction || lifecycleMutation.isPending) {
      return;
    }

    const target = pendingAction;
    setFeedbackError(null);
    setFeedbackSuccess(null);

    try {
      const updated = await lifecycleMutation.mutateAsync({
        channelId: target.channelId,
        action: target.action,
        version: target.version,
        reason,
      });
      setPendingAction(null);
      setFeedbackSuccess(
        `"${updated.display_name}" was ${LIFECYCLE_ACTION_META[target.action].successVerb}.`,
      );
    } catch (error) {
      setPendingAction(null);
      if (isApiError(error) && isAuthFailureError(error)) {
        return;
      }
      setFeedbackError(formatChannelMutationError(error));
    }
  }

  const backLink = (
    <Link
      to={ROUTES.CHANNELS}
      className="inline-flex min-h-[44px] items-center gap-2 rounded-lg border border-border bg-surface-secondary px-3.5 text-sm font-medium text-foreground transition-colors hover:border-accent/50 hover:bg-accent-surface hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
    >
      <ArrowLeft className="h-4 w-4" aria-hidden="true" />
      <span>All channels</span>
    </Link>
  );

  if (detailQuery.isLoading) {
    return (
      <PageContainer
        title="Channel details"
        description="Inspect configuration, weekly schedule preview, destination readiness, and lifecycle controls."
        actions={backLink}
      >
        <div className="space-y-4" aria-busy="true" aria-label="Loading channel details">
          <Skeleton className="h-36 w-full rounded-2xl" />
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <Skeleton className="h-56 w-full rounded-2xl" />
            <Skeleton className="h-56 w-full rounded-2xl" />
          </div>
        </div>
      </PageContainer>
    );
  }

  if (detailQuery.isError && !isAuthFailureError(detailQuery.error)) {
    const isNotFound =
      isApiError(detailQuery.error) &&
      (detailQuery.error.status === 404 || detailQuery.error.code === "channel_not_found");
    return (
      <PageContainer
        title={isNotFound ? "Channel not found" : "Channel unavailable"}
        description="Return to the channel directory or retry loading this channel."
        actions={backLink}
      >
        <Alert
          variant={isNotFound ? "warning" : "error"}
          title={isNotFound ? "Channel not found" : "Could not load channel details"}
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <span>
              {isNotFound
                ? "This channel does not exist under your administrator account."
                : formatChannelMutationError(detailQuery.error)}
            </span>
            {!isNotFound && (
              <Button
                type="button"
                variant="secondary"
                size="sm"
                onClick={() => void detailQuery.refetch()}
                className="min-h-[40px]"
              >
                Try again
              </Button>
            )}
          </div>
        </Alert>
      </PageContainer>
    );
  }

  if (!channel) {
    return null;
  }

  const statusMeta = CHANNEL_STATUS_META[channel.status];
  const allowedActions = getAllowedLifecycleActions(channel.status);
  const accentHex = getValidHexAccent(channel.branding_config.accent_color);
  const settings = channel.settings;
  const schedule = scheduleQuery.data;
  const readiness = schedule?.execution_readiness;
  const slugLocked = channel.status !== "draft" || channel.activated_at !== null;
  const contentPrefs = settings?.content_preferences ?? {};
  const mediaPrefs = settings?.media_preferences ?? {};
  const excludedTopics = listPref(contentPrefs, "excluded_topics");
  const topicPreferences = listPref(contentPrefs, "topic_preferences");

  return (
    <PageContainer
      title={channel.display_name}
      description={
        channel.description ||
        "Independent editorial channel configuration, destination readiness, and lifecycle controls."
      }
      actions={
        <div className="flex flex-wrap items-center gap-2">
          {backLink}
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={
              detailQuery.isFetching || scheduleQuery.isFetching || lifecycleMutation.isPending
            }
            aria-label="Refresh channel details"
            onClick={() => {
              setFeedbackError(null);
              void Promise.all([detailQuery.refetch(), scheduleQuery.refetch()]);
            }}
            className="min-h-[44px]"
          >
            <RefreshCw
              className={
                detailQuery.isFetching || scheduleQuery.isFetching
                  ? "h-4 w-4 animate-spin"
                  : "h-4 w-4"
              }
              aria-hidden="true"
            />
            <span>Refresh</span>
          </Button>
        </div>
      }
    >
      {feedbackSuccess && (
        <Alert variant="success" title="Channel updated">
          {feedbackSuccess}
        </Alert>
      )}

      {feedbackError && (
        <Alert variant="error" title="Lifecycle action failed">
          {feedbackError}
        </Alert>
      )}

      {/* Identity, branding & lifecycle actions hero card */}
      <Card className="overflow-hidden">
        {accentHex && (
          <div className="h-1.5 w-full" style={{ backgroundColor: accentHex }} aria-hidden="true" />
        )}
        <CardContent className="p-5 sm:p-6">
          <div className="flex flex-col gap-5 lg:flex-row lg:items-start lg:justify-between">
            <div className="flex min-w-0 items-start gap-4">
              <div
                aria-hidden="true"
                className="flex h-12 w-12 shrink-0 items-center justify-center rounded-2xl border border-accent/25 bg-accent-surface font-display text-base font-bold text-accent"
                style={accentHex ? { borderColor: `${accentHex}66`, color: accentHex } : undefined}
              >
                {getChannelInitials(channel.display_name)}
              </div>
              <div className="min-w-0 space-y-2">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge variant={statusMeta.variant}>
                    <span
                      aria-hidden="true"
                      className={cn("h-1.5 w-1.5 rounded-full", statusMeta.dotClassName)}
                    />
                    {statusMeta.label}
                  </Badge>
                  <span className="rounded-md border border-border bg-surface-secondary px-2 py-0.5 font-mono text-xs text-foreground-secondary">
                    /{channel.slug}
                  </span>
                  <span className="inline-flex items-center gap-1 text-xs text-foreground-muted">
                    {slugLocked && <Lock className="h-3 w-3" aria-hidden="true" />}
                    <span>{slugLocked ? "Slug locked" : "Draft slug editable"}</span>
                  </span>
                  <span className="text-xs text-foreground-muted">v{channel.version}</span>
                </div>

                {channel.branding_config.tagline && (
                  <p className="text-sm font-medium text-foreground">
                    {channel.branding_config.tagline}
                  </p>
                )}

                <div className="flex flex-wrap gap-x-5 gap-y-1 text-xs text-foreground-muted">
                  <span>Created {formatShortTimestamp(channel.created_at)}</span>
                  {channel.activated_at && (
                    <span>First activated {formatShortTimestamp(channel.activated_at)}</span>
                  )}
                  {channel.paused_at && (
                    <span>Paused {formatShortTimestamp(channel.paused_at)}</span>
                  )}
                  {channel.archived_at && (
                    <span>Archived {formatShortTimestamp(channel.archived_at)}</span>
                  )}
                </div>
              </div>
            </div>

            {/* Context-aware lifecycle & edit controls */}
            <div
              className="flex flex-wrap items-center gap-2 lg:shrink-0"
              aria-label="Channel lifecycle actions"
            >
              {channel.status !== "archived" && (
                <Link
                  to={channelEditPath(channel.id)}
                  className="inline-flex min-h-[44px] items-center justify-center gap-2 rounded-lg border border-border bg-surface-secondary px-4 text-sm font-medium text-foreground transition-colors hover:border-accent/50 hover:bg-accent-surface hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                >
                  <Pencil className="h-4 w-4" aria-hidden="true" />
                  <span>{channel.status === "draft" ? "Resume setup" : "Edit settings"}</span>
                </Link>
              )}
              {allowedActions.map((action, index) => {
                const meta = LIFECYCLE_ACTION_META[action];
                return (
                  <Button
                    key={action}
                    type="button"
                    variant={
                      action === "archive"
                        ? "destructive"
                        : index === 0 && action !== "reactivate"
                          ? "primary"
                          : "secondary"
                    }
                    disabled={lifecycleMutation.isPending}
                    onClick={() =>
                      setPendingAction({
                        channelId: channel.id,
                        channelName: channel.display_name,
                        version: channel.version,
                        action,
                      })
                    }
                    className="min-h-[44px]"
                  >
                    {renderActionIcon(action)}
                    <span>{meta.label}</span>
                  </Button>
                );
              })}
            </div>
          </div>
        </CardContent>
      </Card>

      {/* Truthful execution readiness summary */}
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <ShieldAlert className="h-4 w-4 text-accent" aria-hidden="true" />
              <CardTitle>Execution readiness</CardTitle>
            </div>
            <Badge variant="info">Configuration control plane</Badge>
          </div>
          <CardDescription>
            Distinguishes saved channel preferences from live execution capability. No background AI
            generation or publishing workers are active in this release.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {scheduleQuery.isLoading ? (
            <Skeleton className="h-20 w-full rounded-xl" />
          ) : scheduleQuery.isError ? (
            <Alert variant="warning" title="Schedule readiness preview unavailable">
              Live execution remains disabled. Refresh to retry loading schedule readiness details.
            </Alert>
          ) : readiness ? (
            <>
              <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
                <div className="rounded-xl border border-border bg-surface-secondary/50 p-3">
                  <p className="text-[11px] font-medium uppercase tracking-wide text-foreground-muted">
                    Channel state
                  </p>
                  <p className="mt-1 font-display text-sm font-semibold text-foreground">
                    {readiness.channel_active ? "Active" : statusMeta.label}
                  </p>
                </div>
                <div className="rounded-xl border border-border bg-surface-secondary/50 p-3">
                  <p className="text-[11px] font-medium uppercase tracking-wide text-foreground-muted">
                    Schedule slots
                  </p>
                  <p className="mt-1 font-display text-sm font-semibold text-foreground">
                    {readiness.active_schedule_slots} enabled
                  </p>
                </div>
                <div className="rounded-xl border border-border bg-surface-secondary/50 p-3">
                  <p className="text-[11px] font-medium uppercase tracking-wide text-foreground-muted">
                    Destinations
                  </p>
                  <p className="mt-1 font-display text-sm font-semibold text-foreground">
                    {readiness.connected_destinations} connected ·{" "}
                    {readiness.pending_authorization_destinations} pending
                  </p>
                </div>
                <div className="rounded-xl border border-border bg-surface-secondary/50 p-3">
                  <p className="text-[11px] font-medium uppercase tracking-wide text-foreground-muted">
                    Live publishing
                  </p>
                  <p className="mt-1 font-display text-sm font-semibold text-foreground">
                    {readiness.can_auto_publish_now ? "Operational" : "Inactive"}
                  </p>
                </div>
              </div>

              {readiness.blocking_reasons.length > 0 && (
                <div className="rounded-xl border border-border bg-surface-secondary/40 p-3.5">
                  <p className="mb-2 text-xs font-semibold text-foreground">
                    Current execution gates
                  </p>
                  <ul className="space-y-1 text-xs text-foreground-secondary">
                    {readiness.blocking_reasons.map((reason) => (
                      <li key={reason} className="flex items-start gap-2">
                        <span
                          aria-hidden="true"
                          className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-foreground-muted"
                        />
                        <span>{formatBlockingReason(reason)}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </>
          ) : null}
        </CardContent>
      </Card>

      {/* Configuration summaries (VF-034 editing integration points) */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        {/* Content, Audience & Media */}
        <Card>
          <CardHeader>
            <div className="flex items-center gap-2">
              <Globe2 className="h-4 w-4 text-accent" aria-hidden="true" />
              <CardTitle>Content &amp; audience</CardTitle>
            </div>
            <CardDescription>
              Independent language, target markets, content niches, and media formatting targets.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4 text-xs">
            {settings ? (
              <>
                <div className="flex flex-wrap gap-1.5">
                  {settings.categories.map((slug) => (
                    <Badge key={slug} variant="accent">
                      {formatNicheLabel(slug, nicheCatalog, settings.custom_niches)}
                    </Badge>
                  ))}
                </div>

                <dl className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                  <div className="rounded-xl border border-border/80 bg-surface-secondary/40 p-3">
                    <dt className="text-foreground-muted">Language &amp; regions</dt>
                    <dd className="mt-1 font-medium text-foreground">
                      {settings.language} · {settings.target_regions.join(", ")}
                    </dd>
                  </div>
                  <div className="rounded-xl border border-border/80 bg-surface-secondary/40 p-3">
                    <dt className="text-foreground-muted">IANA timezone</dt>
                    <dd className="mt-1 font-medium text-foreground">{settings.timezone}</dd>
                  </div>
                  <div className="rounded-xl border border-border/80 bg-surface-secondary/40 p-3">
                    <dt className="text-foreground-muted">Video duration range</dt>
                    <dd className="mt-1 font-medium text-foreground">
                      {settings.min_duration_seconds}s–{settings.max_duration_seconds}s (target{" "}
                      {settings.target_duration_seconds}s)
                    </dd>
                  </div>
                  <div className="rounded-xl border border-border/80 bg-surface-secondary/40 p-3">
                    <dt className="text-foreground-muted">Editorial style &amp; tone</dt>
                    <dd className="mt-1 font-medium capitalize text-foreground">
                      {[stringPref(contentPrefs, "style"), stringPref(contentPrefs, "tone")]
                        .filter(Boolean)
                        .join(" · ") || "Default"}
                    </dd>
                  </div>
                </dl>

                {(topicPreferences.length > 0 || excludedTopics.length > 0) && (
                  <div className="space-y-2 border-t border-border/70 pt-3">
                    {topicPreferences.length > 0 && (
                      <p className="text-foreground-secondary">
                        <span className="font-medium text-foreground">Focus topics:</span>{" "}
                        {topicPreferences.join(", ")}
                      </p>
                    )}
                    {excludedTopics.length > 0 && (
                      <p className="text-foreground-secondary">
                        <span className="font-medium text-foreground">Excluded topics:</span>{" "}
                        {excludedTopics.join(", ")}
                      </p>
                    )}
                  </div>
                )}

                {Object.keys(mediaPrefs).length > 0 && (
                  <div className="flex flex-wrap gap-2 border-t border-border/70 pt-3 text-[11px] text-foreground-secondary">
                    {stringPref(mediaPrefs, "tts_voice_profile") && (
                      <span className="rounded-md border border-border bg-surface-secondary px-2 py-1 capitalize">
                        Voice: {stringPref(mediaPrefs, "tts_voice_profile")}
                      </span>
                    )}
                    {stringPref(mediaPrefs, "music_mood") && (
                      <span className="rounded-md border border-border bg-surface-secondary px-2 py-1 capitalize">
                        Music: {stringPref(mediaPrefs, "music_mood")}
                      </span>
                    )}
                    {stringPref(mediaPrefs, "visual_style") && (
                      <span className="rounded-md border border-border bg-surface-secondary px-2 py-1 capitalize">
                        Visuals: {stringPref(mediaPrefs, "visual_style")}
                      </span>
                    )}
                  </div>
                )}
              </>
            ) : (
              <p className="text-foreground-secondary">Settings summary unavailable.</p>
            )}
          </CardContent>
        </Card>

        {/* Automation & Weekly Schedule */}
        <Card>
          <CardHeader>
            <div className="flex items-center gap-2">
              <CalendarClock className="h-4 w-4 text-accent" aria-hidden="true" />
              <CardTitle>Automation &amp; weekly schedule</CardTitle>
            </div>
            <CardDescription>
              Channel-local daily generation limits, manual review guardrails, and recurring slots.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4 text-xs">
            {settings && (
              <dl className="grid grid-cols-2 gap-2.5">
                <div className="rounded-xl border border-border/80 bg-surface-secondary/40 p-3">
                  <dt className="text-foreground-muted">Automation mode</dt>
                  <dd className="mt-1 font-medium text-foreground">
                    {AUTOMATION_MODE_LABELS[settings.automation_mode]}
                  </dd>
                </div>
                <div className="rounded-xl border border-border/80 bg-surface-secondary/40 p-3">
                  <dt className="text-foreground-muted">Daily target / cap</dt>
                  <dd className="mt-1 font-medium text-foreground">
                    {settings.daily_target} target · {settings.daily_generation_limit} max/day
                  </dd>
                </div>
                <div className="rounded-xl border border-border/80 bg-surface-secondary/40 p-3">
                  <dt className="text-foreground-muted">Auto-generate / publish</dt>
                  <dd className="mt-1 font-medium text-foreground">
                    {settings.auto_generate ? "Gen on" : "Gen off"} ·{" "}
                    {settings.auto_publish ? "Publish pref on" : "Publish off"}
                  </dd>
                </div>
                <div className="rounded-xl border border-border/80 bg-surface-secondary/40 p-3">
                  <dt className="text-foreground-muted">Manual review</dt>
                  <dd className="mt-1 font-medium text-foreground">
                    {settings.require_manual_review ? "Required" : "Optional"}
                  </dd>
                </div>
              </dl>
            )}

            <div className="space-y-2 border-t border-border/70 pt-3">
              <p className="font-semibold text-foreground">Configured weekly slots</p>
              {schedule && schedule.slots.length > 0 ? (
                <div className="flex flex-wrap gap-1.5">
                  {schedule.slots.map((slot) => (
                    <span
                      key={slot.id}
                      className={cn(
                        "inline-flex items-center gap-1 rounded-md border px-2 py-1 font-mono text-[11px]",
                        slot.enabled
                          ? "border-accent/30 bg-accent-surface text-accent"
                          : "border-border bg-surface-secondary text-foreground-muted line-through",
                      )}
                    >
                      <span>
                        {WEEKDAY_SHORT_LABELS[slot.day_of_week] ?? `D${slot.day_of_week}`}
                      </span>
                      <span>{slot.slot_time_local}</span>
                    </span>
                  ))}
                </div>
              ) : (
                <p className="text-foreground-muted">No weekly publishing slots configured yet.</p>
              )}

              {schedule && schedule.next_scheduled_previews.length > 0 && (
                <div className="pt-2">
                  <p className="mb-1.5 font-medium text-foreground-secondary">
                    Upcoming UTC slot projections ({schedule.timezone})
                  </p>
                  <ul className="space-y-1 text-[11px] text-foreground-muted">
                    {schedule.next_scheduled_previews.slice(0, 4).map((preview) => (
                      <li
                        key={`${preview.day_of_week}-${preview.slot_time_local}-${preview.scheduled_utc}`}
                        className="flex items-center justify-between gap-2"
                      >
                        <span className="font-mono text-foreground">
                          {formatUtcInstant(preview.scheduled_utc)}
                        </span>
                        <span>
                          {WEEKDAY_SHORT_LABELS[preview.day_of_week]} {preview.slot_time_local}
                          {preview.dst_adjustment !== "none" ? " (DST adjusted)" : ""}
                        </span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          </CardContent>
        </Card>
      </div>

      {/* Publishing Destinations & Branding */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader>
            <div className="flex items-center gap-2">
              <Share2 className="h-4 w-4 text-accent" aria-hidden="true" />
              <CardTitle>Publishing destinations</CardTitle>
            </div>
            <CardDescription>
              Per-platform destination status across YouTube Shorts and Facebook Reels. OAuth
              linking will be enabled in a future release.
            </CardDescription>
          </CardHeader>
          <CardContent>
            {channel.destinations.length === 0 ? (
              <div className="rounded-xl border border-dashed border-border bg-surface-secondary/30 p-5 text-center">
                <p className="text-sm font-medium text-foreground">
                  No publishing destinations configured
                </p>
                <p className="mt-1 text-xs text-foreground-secondary">
                  Each logical channel supports independent YouTube Shorts and Facebook Reels
                  destinations without multiplying daily generation limits.
                </p>
              </div>
            ) : (
              <ul className="divide-y divide-border/80 rounded-xl border border-border">
                {channel.destinations.map((dest) => {
                  const destBadge = formatDestinationStatusBadge(dest.status, dest.oauth_connected);
                  return (
                    <li
                      key={dest.id}
                      className="flex flex-col gap-2 p-3.5 sm:flex-row sm:items-center sm:justify-between"
                    >
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="font-medium text-sm text-foreground">
                            {dest.display_name}
                          </span>
                          <Badge variant="outline">{formatPlatformLabel(dest.platform)}</Badge>
                        </div>
                        <p className="mt-0.5 text-xs text-foreground-muted">
                          {dest.external_handle ? `${dest.external_handle} · ` : ""}
                          Daily publish cap: {dest.daily_publish_limit}/day
                        </p>
                      </div>
                      <Badge variant={destBadge.variant} className="w-fit shrink-0">
                        {destBadge.label}
                      </Badge>
                    </li>
                  );
                })}
              </ul>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <div className="flex items-center gap-2">
              <Palette className="h-4 w-4 text-accent" aria-hidden="true" />
              <CardTitle>Brand &amp; workspace</CardTitle>
            </div>
            <CardDescription>Stored editorial branding and upcoming editor entry.</CardDescription>
          </CardHeader>
          <CardContent className="space-y-3 text-xs">
            <dl className="space-y-2.5">
              <div>
                <dt className="text-foreground-muted">Watermark</dt>
                <dd className="mt-0.5 font-mono text-foreground">
                  {channel.branding_config.watermark_text || "Not set"}
                </dd>
              </div>
              <div>
                <dt className="text-foreground-muted">Accent color</dt>
                <dd className="mt-0.5 flex items-center gap-2 font-mono text-foreground">
                  {accentHex && (
                    <span
                      aria-hidden="true"
                      className="inline-block h-3.5 w-3.5 rounded-full border border-border"
                      style={{ backgroundColor: accentHex }}
                    />
                  )}
                  <span>{accentHex || "Default Electric Violet"}</span>
                </dd>
              </div>
              {channel.branding_config.brand_voice_summary && (
                <div>
                  <dt className="text-foreground-muted">Brand voice</dt>
                  <dd className="mt-0.5 leading-relaxed text-foreground-secondary">
                    {channel.branding_config.brand_voice_summary}
                  </dd>
                </div>
              )}
            </dl>

            {channel.status === "archived" ? (
              <div className="rounded-xl border border-border bg-surface-secondary/50 p-3 text-foreground-secondary">
                <p className="font-medium text-foreground">Editing locked while archived</p>
                <p className="mt-1 leading-relaxed">
                  Reactivate this channel to Paused before modifying branding, audience, content, or
                  video preferences.
                </p>
              </div>
            ) : (
              <Link
                to={channelEditPath(channel.id)}
                className="inline-flex min-h-[44px] w-full items-center justify-center gap-2 rounded-xl border border-border bg-surface-secondary px-4 text-xs font-medium text-foreground transition-colors hover:border-accent/50 hover:bg-accent-surface hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              >
                <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
                <span>
                  {channel.status === "draft"
                    ? "Continue channel setup"
                    : "Edit general, audience, content & video"}
                </span>
              </Link>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Footer safety reminder */}
      <div className="flex items-center gap-2 text-xs text-foreground-muted">
        <Sparkles className="h-3.5 w-3.5 shrink-0 text-accent" aria-hidden="true" />
        <span>
          Historical channels and audit logs are preserved via Archive—permanent deletion is
          intentionally disabled.
        </span>
      </div>

      <ChannelLifecycleDialog
        pending={pendingAction}
        isBusy={lifecycleMutation.isPending}
        onCancel={() => setPendingAction(null)}
        onConfirm={(reason) => void handleConfirmLifecycle(reason)}
      />
    </PageContainer>
  );
}
