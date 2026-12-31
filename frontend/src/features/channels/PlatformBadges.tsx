import { Badge } from "@/components/ui";
import { formatDestinationReadinessLabel } from "@/features/channels/channelFormatters";
import type { DestinationSummary } from "@/types/channels";

export function YouTubeIcon({ className = "h-3.5 w-3.5" }: { readonly className?: string }) {
  return (
    <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" className={className}>
      <path d="M23.5 6.2a3.02 3.02 0 0 0-2.12-2.14C19.5 3.55 12 3.55 12 3.55s-7.5 0-9.38.51A3.02 3.02 0 0 0 .5 6.2 31.6 31.6 0 0 0 0 12a31.6 31.6 0 0 0 .5 5.8 3.02 3.02 0 0 0 2.12 2.14c1.88.51 9.38.51 9.38.51s7.5 0 9.38-.51a3.02 3.02 0 0 0 2.12-2.14A31.6 31.6 0 0 0 24 12a31.6 31.6 0 0 0-.5-5.8ZM9.6 15.6V8.4l6.25 3.6-6.25 3.6Z" />
    </svg>
  );
}

export function FacebookIcon({ className = "h-3.5 w-3.5" }: { readonly className?: string }) {
  return (
    <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" className={className}>
      <path d="M22.68 0H1.32C.59 0 0 .59 0 1.32v21.36C0 23.41.59 24 1.32 24h11.5v-9.29H9.69v-3.62h3.13V8.41c0-3.1 1.89-4.79 4.66-4.79 1.32 0 2.46.1 2.79.14v3.24h-1.92c-1.5 0-1.79.71-1.79 1.76v2.31h3.58l-.47 3.62h-3.11V24h6.12c.73 0 1.32-.59 1.32-1.32V1.32C24 .59 23.41 0 22.68 0Z" />
    </svg>
  );
}

export function PlatformChip({ platform }: { readonly platform: string }) {
  if (platform === "youtube") {
    return (
      <span
        title="YouTube Shorts"
        className="inline-flex items-center gap-1 rounded-md border border-border bg-card px-2 py-0.5 text-[11px] font-medium text-foreground"
      >
        <YouTubeIcon className="h-3.5 w-3.5 shrink-0 text-[#FF0033]" />
        <span>YouTube</span>
      </span>
    );
  }
  if (platform === "facebook") {
    return (
      <span
        title="Facebook Reels"
        className="inline-flex items-center gap-1 rounded-md border border-border bg-card px-2 py-0.5 text-[11px] font-medium text-foreground"
      >
        <FacebookIcon className="h-3.5 w-3.5 shrink-0 text-[#1877F2]" />
        <span>Facebook</span>
      </span>
    );
  }
  return (
    <span className="inline-flex items-center rounded-md border border-border bg-card px-2 py-0.5 text-[11px] font-medium capitalize text-foreground">
      {platform.replace(/_/g, " ")}
    </span>
  );
}

export function DestinationReadinessRow({
  summary,
}: {
  readonly summary: DestinationSummary | null | undefined;
}) {
  const readiness = formatDestinationReadinessLabel(summary);
  const platforms = Array.isArray(summary?.platforms) ? summary.platforms : [];
  const hasValidCounts =
    summary !== null &&
    summary !== undefined &&
    typeof summary.total === "number" &&
    Number.isFinite(summary.total) &&
    typeof summary.active === "number" &&
    Number.isFinite(summary.active) &&
    typeof summary.pending === "number" &&
    Number.isFinite(summary.pending);
  const disconnectedCount = hasValidCounts
    ? Math.max(0, summary.total - summary.active - summary.pending)
    : 0;

  return (
    <div className="flex flex-wrap items-center justify-end gap-1.5">
      {platforms.map((platform) => (
        <PlatformChip key={platform} platform={platform} />
      ))}
      <Badge variant={readiness.variant} className="shrink-0 px-2 py-0 text-[11px]">
        {readiness.label}
      </Badge>
      {hasValidCounts && disconnectedCount > 0 && (summary.active > 0 || summary.pending > 0) && (
        <Badge variant="default" className="shrink-0 px-2 py-0 text-[11px]">
          {disconnectedCount} inactive
        </Badge>
      )}
    </div>
  );
}
