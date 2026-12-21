import {
  Archive,
  ArrowUpRight,
  Clock,
  Globe2,
  Pause,
  Play,
  RotateCcw,
  Share2,
  Sparkles,
} from "lucide-react";
import { Link } from "react-router";

import { channelDetailPath } from "@/app/routes";
import { Badge, Button, Card } from "@/components/ui";
import {
  AUTOMATION_MODE_LABELS,
  CHANNEL_STATUS_META,
  formatDestinationReadinessLabel,
  formatNicheLabel,
  formatPlatformLabel,
  getAllowedLifecycleActions,
  getChannelInitials,
  LIFECYCLE_ACTION_META,
} from "@/features/channels/channelFormatters";
import { cn } from "@/lib/cn";
import type { ChannelLifecycleAction, ChannelListItem, NicheMetadataItem } from "@/types/channels";

export interface ChannelCardProps {
  readonly channel: ChannelListItem;
  readonly nicheCatalog: readonly NicheMetadataItem[];
  readonly actionBusy: boolean;
  readonly onRequestLifecycleAction: (
    channel: ChannelListItem,
    action: ChannelLifecycleAction,
  ) => void;
}

function renderActionIcon(action: ChannelLifecycleAction) {
  switch (action) {
    case "activate":
    case "resume":
      return <Play className="h-3.5 w-3.5" aria-hidden="true" />;
    case "pause":
      return <Pause className="h-3.5 w-3.5" aria-hidden="true" />;
    case "archive":
      return <Archive className="h-3.5 w-3.5" aria-hidden="true" />;
    case "reactivate":
      return <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />;
  }
}

export function ChannelCard({
  channel,
  nicheCatalog,
  actionBusy,
  onRequestLifecycleAction,
}: ChannelCardProps) {
  const statusMeta = CHANNEL_STATUS_META[channel.status];
  const destinationMeta = formatDestinationReadinessLabel(channel.destination_summary);
  const allowedActions = getAllowedLifecycleActions(channel.status);
  const primaryAction = allowedActions[0];
  const secondaryAction = allowedActions[1];

  const visibleCategories = channel.categories.slice(0, 3);
  const remainingCategories = Math.max(0, channel.categories.length - visibleCategories.length);

  const visibleRegions = channel.target_regions.slice(0, 3).join(", ");
  const extraRegionCount = Math.max(0, channel.target_regions.length - 3);
  const audienceSummary = `${channel.language.toUpperCase()} · ${visibleRegions}${
    extraRegionCount > 0 ? ` +${extraRegionCount}` : ""
  }`;

  const platforms = channel.destination_summary.platforms;

  return (
    <Card
      role="article"
      aria-label={`Channel ${channel.display_name}`}
      className="flex flex-col justify-between p-5 transition-colors duration-150 hover:border-accent/40"
    >
      <div className="space-y-4">
        {/* Identity & lifecycle status */}
        <div className="flex items-start justify-between gap-3">
          <div className="flex min-w-0 items-center gap-3">
            <div
              aria-hidden="true"
              className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-accent/25 bg-accent-surface font-display text-sm font-semibold text-accent"
            >
              {getChannelInitials(channel.display_name)}
            </div>
            <div className="min-w-0">
              <h2 className="truncate font-display text-base font-semibold tracking-tight text-foreground">
                <Link
                  to={channelDetailPath(channel.id)}
                  className="rounded-sm hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                >
                  {channel.display_name}
                </Link>
              </h2>
              <p className="truncate font-mono text-xs text-foreground-muted">/{channel.slug}</p>
            </div>
          </div>

          <Badge variant={statusMeta.variant} className="shrink-0">
            <span
              aria-hidden="true"
              className={cn("h-1.5 w-1.5 rounded-full", statusMeta.dotClassName)}
            />
            {statusMeta.label}
          </Badge>
        </div>

        {/* Optional editorial description */}
        {channel.description && (
          <p className="line-clamp-2 text-xs leading-relaxed text-foreground-secondary">
            {channel.description}
          </p>
        )}

        {/* Content niches */}
        <div className="flex flex-wrap gap-1.5" aria-label="Content niches">
          {visibleCategories.map((slug) => (
            <span
              key={slug}
              className="inline-flex items-center rounded-md border border-border bg-surface-secondary px-2 py-0.5 text-[11px] font-medium text-foreground-secondary"
            >
              {formatNicheLabel(slug, nicheCatalog)}
            </span>
          ))}
          {remainingCategories > 0 && (
            <span className="inline-flex items-center rounded-md border border-border bg-surface-secondary px-2 py-0.5 text-[11px] font-medium text-foreground-muted">
              +{remainingCategories} more
            </span>
          )}
        </div>

        {/* Compact operational metadata */}
        <dl className="grid grid-cols-1 gap-2.5 rounded-xl border border-border/80 bg-surface-secondary/50 p-3 text-xs">
          <div className="flex items-center justify-between gap-2">
            <dt className="flex items-center gap-1.5 text-foreground-muted">
              <Globe2 className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <span>Audience</span>
            </dt>
            <dd className="truncate font-medium text-foreground">{audienceSummary}</dd>
          </div>

          <div className="flex items-center justify-between gap-2">
            <dt className="flex items-center gap-1.5 text-foreground-muted">
              <Clock className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <span>Timezone</span>
            </dt>
            <dd className="truncate font-medium text-foreground">{channel.timezone}</dd>
          </div>

          <div className="flex items-center justify-between gap-2">
            <dt className="flex items-center gap-1.5 text-foreground-muted">
              <Sparkles className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <span>Cadence</span>
            </dt>
            <dd className="truncate font-medium text-foreground">
              {channel.daily_target}/day · {AUTOMATION_MODE_LABELS[channel.automation_mode]}
              {channel.auto_publish ? " · Auto-pub pref" : ""}
            </dd>
          </div>

          <div className="flex items-center justify-between gap-2">
            <dt className="flex items-center gap-1.5 text-foreground-muted">
              <Share2 className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              <span>Platforms</span>
            </dt>
            <dd className="flex min-w-0 items-center gap-1.5">
              {platforms.length > 0 && (
                <span className="truncate text-[11px] text-foreground-secondary">
                  {platforms.map(formatPlatformLabel).join(", ")}
                </span>
              )}
              <Badge variant={destinationMeta.variant} className="shrink-0 px-2 py-0 text-[11px]">
                {destinationMeta.label}
              </Badge>
            </dd>
          </div>
        </dl>
      </div>

      {/* Footer actions (44px accessible touch targets) */}
      <div className="mt-4 flex flex-wrap items-center justify-between gap-2 border-t border-border/80 pt-3.5">
        <Link
          to={channelDetailPath(channel.id)}
          className="inline-flex min-h-[44px] items-center gap-1.5 rounded-lg border border-border bg-surface-secondary px-3 text-xs font-medium text-foreground transition-colors hover:border-accent/50 hover:bg-accent-surface hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
        >
          <span>Details</span>
          <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
        </Link>

        <div className="flex flex-wrap items-center gap-2">
          {primaryAction && (
            <Button
              type="button"
              size="sm"
              variant={primaryAction === "reactivate" ? "secondary" : "primary"}
              disabled={actionBusy}
              onClick={() => onRequestLifecycleAction(channel, primaryAction)}
              className="min-h-[44px] px-3.5"
            >
              {renderActionIcon(primaryAction)}
              <span>{LIFECYCLE_ACTION_META[primaryAction].label}</span>
            </Button>
          )}
          {secondaryAction && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={actionBusy}
              aria-label={`${LIFECYCLE_ACTION_META[secondaryAction].label} ${channel.display_name}`}
              onClick={() => onRequestLifecycleAction(channel, secondaryAction)}
              className="min-h-[44px] px-3"
            >
              {renderActionIcon(secondaryAction)}
              <span>{LIFECYCLE_ACTION_META[secondaryAction].label}</span>
            </Button>
          )}
        </div>
      </div>
    </Card>
  );
}
