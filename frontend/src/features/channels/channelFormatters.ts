import type { BadgeVariant } from "@/components/ui/Badge";
import { isApiError, isBackendUnavailableError } from "@/services/apiError";
import type {
  AutomationMode,
  ChannelLifecycleAction,
  ChannelStatus,
  CustomNicheDefinition,
  DestinationSummary,
  NicheMetadataItem,
} from "@/types/channels";

export interface StatusPresentation {
  readonly label: string;
  readonly variant: BadgeVariant;
  readonly dotClassName: string;
}

export const CHANNEL_STATUS_META: Record<ChannelStatus, StatusPresentation> = {
  active: {
    label: "Active",
    variant: "success",
    dotClassName: "bg-[var(--vf-success-fg)]",
  },
  draft: {
    label: "Draft",
    variant: "default",
    dotClassName: "bg-foreground-muted",
  },
  paused: {
    label: "Paused",
    variant: "warning",
    dotClassName: "bg-[var(--vf-warning-fg)]",
  },
  archived: {
    label: "Archived",
    variant: "error",
    dotClassName: "bg-[var(--vf-error-fg)]",
  },
};

export const AUTOMATION_MODE_LABELS: Record<AutomationMode, string> = {
  manual: "Manual",
  semi_auto: "Semi-Auto",
  full_auto: "Full Auto",
};

export const WEEKDAY_SHORT_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"] as const;

export const PLATFORM_LABELS: Record<string, string> = {
  youtube: "YouTube Shorts",
  facebook: "Facebook Reels",
};

export interface LifecycleActionMeta {
  readonly action: ChannelLifecycleAction;
  readonly label: string;
  readonly confirmTitle: string;
  readonly confirmLabel: string;
  readonly variant: "default" | "warning" | "danger";
  readonly description: (channelName: string) => string;
  readonly warningPoints: readonly string[];
  readonly successVerb: string;
}

export const LIFECYCLE_ACTION_META: Record<ChannelLifecycleAction, LifecycleActionMeta> = {
  activate: {
    action: "activate",
    label: "Activate",
    confirmTitle: "Activate channel",
    confirmLabel: "Activate channel",
    variant: "default",
    description: (name) =>
      `Move "${name}" from Draft to Active status so it is ready for future workflow milestones.`,
    warningPoints: [
      "The channel slug becomes permanently immutable after first activation.",
      "AI generation and publishing workers are not yet deployed, so activating will not publish live videos.",
    ],
    successVerb: "activated",
  },
  pause: {
    action: "pause",
    label: "Pause",
    confirmTitle: "Pause channel",
    confirmLabel: "Pause channel",
    variant: "warning",
    description: (name) =>
      `Pause "${name}" to mark it execution-ineligible while keeping all configuration and history intact.`,
    warningPoints: [
      "Settings, schedules, and destination configurations remain preserved.",
      "You can resume this channel at any time.",
    ],
    successVerb: "paused",
  },
  resume: {
    action: "resume",
    label: "Resume",
    confirmTitle: "Resume channel",
    confirmLabel: "Resume channel",
    variant: "default",
    description: (name) =>
      `Return "${name}" from Paused to Active status using its saved configuration.`,
    warningPoints: [
      "If this channel has not been activated before, its slug will become permanently immutable.",
      "Live generation and publishing remain inactive until worker and OAuth integrations are deployed.",
    ],
    successVerb: "resumed",
  },
  archive: {
    action: "archive",
    label: "Archive",
    confirmTitle: "Archive channel",
    confirmLabel: "Archive channel",
    variant: "danger",
    description: (name) =>
      `Archive "${name}" to retire it safely without deleting historical records.`,
    warningPoints: [
      "Archiving immediately disables auto-generation and auto-publishing and resets manual review to required.",
      "Archived channels cannot be edited until reactivated.",
      "All historical data, settings, and audit logs are preserved—channels are never permanently deleted.",
    ],
    successVerb: "archived",
  },
  reactivate: {
    action: "reactivate",
    label: "Reactivate",
    confirmTitle: "Reactivate archived channel",
    confirmLabel: "Reactivate to Paused",
    variant: "warning",
    description: (name) =>
      `Restore "${name}" from Archived into Paused status for safe configuration review.`,
    warningPoints: [
      "Reactivated channels always return to Paused—never directly to Active.",
      "Automatic publishing remains disabled until explicitly reconfigured.",
    ],
    successVerb: "reactivated to Paused",
  },
};

export function getAllowedLifecycleActions(
  status: ChannelStatus,
): readonly ChannelLifecycleAction[] {
  switch (status) {
    case "draft":
      return ["activate", "archive"];
    case "active":
      return ["pause", "archive"];
    case "paused":
      return ["resume", "archive"];
    case "archived":
      return ["reactivate"];
  }
}

export function getChannelInitials(displayName: string): string {
  const words = displayName.trim().split(/\s+/).filter(Boolean);
  if (words.length === 0) return "VF";
  if (words.length === 1) return words[0]!.slice(0, 2).toUpperCase();
  return `${words[0]![0] ?? ""}${words[1]![0] ?? ""}`.toUpperCase();
}

export function getValidHexAccent(color: string | undefined): string | null {
  if (!color) return null;
  return /^#[0-9A-Fa-f]{6}$/.test(color) ? color : null;
}

export function formatNicheLabel(
  slug: string,
  catalog: readonly NicheMetadataItem[] = [],
  customNiches: readonly CustomNicheDefinition[] = [],
): string {
  const fromCatalog = catalog.find((item) => item.slug === slug);
  if (fromCatalog) return fromCatalog.label;
  const fromCustom = customNiches.find((item) => item.slug === slug);
  if (fromCustom) return fromCustom.label;
  return slug
    .split("_")
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}

export function formatPlatformLabel(platform: string): string {
  return PLATFORM_LABELS[platform] ?? platform.replace(/_/g, " ");
}

function isValidNonNegativeInt(value: unknown): value is number {
  return (
    typeof value === "number" && Number.isFinite(value) && Number.isInteger(value) && value >= 0
  );
}

export function formatDestinationReadinessLabel(summary: DestinationSummary | null | undefined): {
  label: string;
  variant: BadgeVariant;
} {
  if (
    !summary ||
    !isValidNonNegativeInt(summary.total) ||
    !isValidNonNegativeInt(summary.active) ||
    !isValidNonNegativeInt(summary.pending)
  ) {
    return { label: "Unavailable", variant: "outline" };
  }
  if (summary.total === 0) {
    return { label: "Not configured", variant: "outline" };
  }
  if (summary.active > 0) {
    return {
      label:
        summary.pending > 0
          ? `${summary.active} connected · ${summary.pending} pending OAuth`
          : `${summary.active} connected`,
      variant: "success",
    };
  }
  if (summary.pending > 0) {
    return {
      label: `${summary.pending} pending OAuth`,
      variant: "info",
    };
  }
  return {
    label: `${summary.total} disconnected`,
    variant: "default",
  };
}

export function formatDestinationStatusBadge(
  status: string,
  oauthConnected: boolean,
): { label: string; variant: BadgeVariant } {
  if (oauthConnected && status === "active") {
    return { label: "Connected", variant: "success" };
  }
  switch (status) {
    case "pending":
      return { label: "Pending OAuth", variant: "info" };
    case "disabled":
      return { label: "Disabled", variant: "warning" };
    case "disconnected":
      return { label: "Disconnected", variant: "default" };
    case "revoked":
    case "error":
      return { label: status === "revoked" ? "Revoked" : "Error", variant: "error" };
    default:
      return { label: status, variant: "outline" };
  }
}

export function formatBlockingReason(reason: string): string {
  switch (reason) {
    case "channel_archived":
      return "Channel is archived and cannot execute automated workflows.";
    case "channel_not_active":
      return "Channel is not in Active status.";
    case "auto_generate_disabled":
      return "Automatic generation is disabled in channel settings.";
    case "auto_publish_disabled_or_manual_review_required":
      return "Automatic publishing is disabled or manual review is required.";
    case "no_enabled_schedule_slots":
      return "No enabled weekly publishing slots are configured.";
    case "no_configured_destinations":
      return "No publishing destinations are configured for this channel.";
    case "destinations_pending_oauth_authorization":
      return "Configured destinations are awaiting OAuth authorization.";
    case "no_connected_destinations":
      return "No verified platform destination is connected yet.";
    case "no_destination_auto_publish_enabled":
      return "Destination-level auto-publishing is disabled.";
    case "oauth_integrations_not_configured":
      return "Official YouTube and Facebook OAuth integrations are not yet enabled.";
    case "worker_pipeline_not_deployed":
      return "AI generation, scheduling, and publishing workers are not yet deployed.";
    default:
      return reason.replace(/_/g, " ");
  }
}

export function formatShortTimestamp(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

export function formatUtcInstant(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return `${new Intl.DateTimeFormat("en-US", {
    weekday: "short",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
    timeZone: "UTC",
  }).format(date)} UTC`;
}

export function formatChannelMutationError(error: unknown): string {
  if (!isApiError(error)) {
    return "Unable to complete the channel action right now. Please try again.";
  }

  if (error.status === 409 && error.code === "version_conflict") {
    return "This channel was updated in another session. Latest data has been refreshed—please review and try again.";
  }
  if (error.status === 409 && error.code === "channel_archived") {
    return "This channel is archived. Reactivate it before making changes.";
  }
  if (error.status === 409 && error.code === "invalid_state_transition") {
    return `${error.message} Latest channel state has been refreshed.`;
  }
  if (error.status === 403 && error.code === "csrf_failed") {
    return "Security verification refreshed. Please retry your action.";
  }
  if (error.status === 404 || error.code === "channel_not_found") {
    return "This channel could not be found under your administrator account.";
  }
  if (error.status === 422) {
    return error.message || "Channel prerequisites were not met for this action.";
  }
  if (error.status === 429 || error.code === "rate_limited") {
    return error.retryAfterSeconds !== null && error.retryAfterSeconds > 0
      ? `Too many requests. Please wait ${error.retryAfterSeconds} seconds before trying again.`
      : "Too many requests. Please wait briefly before trying again.";
  }
  if (isBackendUnavailableError(error)) {
    return "The channel service is temporarily unavailable. Please try again shortly.";
  }
  return error.message;
}
