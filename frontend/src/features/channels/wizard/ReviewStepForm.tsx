import { AlertTriangle, CheckCircle2, Edit3, Rocket, ShieldCheck, XCircle } from "lucide-react";

import {
  Alert,
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui";
import {
  AUTOMATION_MODE_LABELS,
  CHANNEL_STATUS_META,
  formatBlockingReason,
  formatDestinationStatusBadge,
  formatNicheLabel,
  formatUtcInstant,
  getChannelInitials,
  getValidHexAccent,
  WEEKDAY_SHORT_LABELS,
} from "@/features/channels/channelFormatters";
import { FacebookIcon, YouTubeIcon } from "@/features/channels/PlatformBadges";
import type { ChannelWizardFormState } from "@/features/channels/wizard/wizardConfig";
import type {
  ChannelDestinationResponse,
  ChannelScheduleResponse,
  ChannelStatus,
  ExecutionReadiness,
  NicheMetadataItem,
} from "@/types/channels";

export interface ReviewStepFormProps {
  readonly formState: ChannelWizardFormState;
  readonly channelStatus: ChannelStatus;
  readonly scheduleResponse: ChannelScheduleResponse | null;
  readonly destinations: readonly ChannelDestinationResponse[];
  readonly readiness: ExecutionReadiness | null;
  readonly nicheCatalog: readonly NicheMetadataItem[];
  readonly disabled: boolean;
  readonly onEditStep: (stepIndex: number) => void;
  readonly onRequestActivate: () => void;
}

export function ReviewStepForm({
  formState,
  channelStatus,
  scheduleResponse,
  destinations,
  readiness,
  nicheCatalog,
  disabled,
  onEditStep,
  onRequestActivate,
}: ReviewStepFormProps) {
  const statusMeta = CHANNEL_STATUS_META[channelStatus];
  const accent = getValidHexAccent(formState.general.accent_color) ?? "#7443EE";

  const enabledSlots = formState.schedule.slots.filter((s) => s.enabled);
  const activeDestinations = destinations.filter(
    (d) => d.status !== "disconnected" && d.status !== "revoked",
  );

  const canActivateDraft = channelStatus === "draft" && !disabled;

  return (
    <div className="space-y-6">
      {/* Identity & Branding */}
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <CardTitle>1. Channel identity &amp; branding</CardTitle>
            {!disabled && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => onEditStep(0)}
                className="h-8 text-xs"
              >
                <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Edit</span>
              </Button>
            )}
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="flex flex-wrap items-center gap-3.5">
            <div
              aria-hidden="true"
              className="flex h-12 w-12 shrink-0 items-center justify-center rounded-2xl border font-display text-base font-bold"
              style={{
                borderColor: `${accent}66`,
                backgroundColor: `${accent}1F`,
                color: accent,
              }}
            >
              {getChannelInitials(formState.general.display_name || "VF")}
            </div>
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-2">
                <p className="font-display text-base font-semibold text-foreground">
                  {formState.general.display_name || "Untitled channel"}
                </p>
                <Badge variant={statusMeta.variant}>{statusMeta.label}</Badge>
              </div>
              <p className="font-mono text-xs text-foreground-muted">
                /{formState.general.slug || "channel-slug"}
              </p>
            </div>
          </div>
          {formState.general.description && (
            <p className="text-sm text-foreground-secondary">{formState.general.description}</p>
          )}
          <div className="flex flex-wrap gap-3 text-xs text-foreground-muted">
            {formState.general.tagline && <span>Tagline: {formState.general.tagline}</span>}
            {formState.general.watermark_text && (
              <span className="font-mono">Watermark: {formState.general.watermark_text}</span>
            )}
          </div>
        </CardContent>
      </Card>

      {/* Grid of Audience, Content, Video, Automation */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        {/* 2. Audience */}
        <Card>
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle>2. Audience &amp; timezone</CardTitle>
              {!disabled && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => onEditStep(1)}
                  className="h-8 text-xs"
                >
                  <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Edit</span>
                </Button>
              )}
            </div>
          </CardHeader>
          <CardContent className="space-y-2 text-xs">
            <div className="flex justify-between gap-2">
              <span className="text-foreground-muted">Language</span>
              <span className="font-mono font-medium text-foreground">
                {formState.audience.language}
              </span>
            </div>
            <div className="flex justify-between gap-2">
              <span className="text-foreground-muted">Target regions</span>
              <span className="font-mono font-medium text-foreground">
                {formState.audience.target_regions.join(", ")}
              </span>
            </div>
            <div className="flex justify-between gap-2">
              <span className="text-foreground-muted">Timezone</span>
              <span className="font-mono font-medium text-foreground">
                {formState.audience.timezone}
              </span>
            </div>
            <div className="flex justify-between gap-2">
              <span className="text-foreground-muted">Age group</span>
              <span className="font-medium text-foreground">
                {formState.audience.audience_age_group.replace(/_/g, " ")}
              </span>
            </div>
          </CardContent>
        </Card>

        {/* 3. Content */}
        <Card>
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle>3. Niches &amp; content</CardTitle>
              {!disabled && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => onEditStep(2)}
                  className="h-8 text-xs"
                >
                  <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Edit</span>
                </Button>
              )}
            </div>
          </CardHeader>
          <CardContent className="space-y-2.5 text-xs">
            <div className="flex flex-wrap gap-1.5">
              {formState.content.categories.map((slug) => (
                <Badge key={slug} variant="accent">
                  {formatNicheLabel(slug, nicheCatalog, formState.content.custom_niches)}
                </Badge>
              ))}
            </div>
            <div className="flex justify-between gap-2">
              <span className="text-foreground-muted">Style &amp; tone</span>
              <span className="font-medium text-foreground">
                {[formState.content.style || "default", formState.content.tone || "default"]
                  .map((s) => s.replace(/_/g, " "))
                  .join(" · ")}
              </span>
            </div>
            <div className="flex justify-between gap-2">
              <span className="text-foreground-muted">Safety &amp; originality</span>
              <span className="font-medium text-foreground">
                {formState.content.content_safety_level} ·{" "}
                {formState.content.require_originality_check ? "originality on" : "originality off"}
              </span>
            </div>
          </CardContent>
        </Card>

        {/* 4. Video Style */}
        <Card>
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle>4. Video &amp; media style</CardTitle>
              {!disabled && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => onEditStep(3)}
                  className="h-8 text-xs"
                >
                  <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Edit</span>
                </Button>
              )}
            </div>
          </CardHeader>
          <CardContent className="space-y-2 text-xs">
            <div className="flex justify-between gap-2">
              <span className="text-foreground-muted">Duration bounds</span>
              <span className="font-mono font-medium text-foreground">
                {formState.video_style.min_duration_seconds}s –{" "}
                {formState.video_style.target_duration_seconds}s –{" "}
                {formState.video_style.max_duration_seconds}s
              </span>
            </div>
            <div className="flex justify-between gap-2">
              <span className="text-foreground-muted">Voice &amp; pacing</span>
              <span className="font-medium text-foreground">
                {(formState.video_style.tts_voice_profile || "default").replace(/_/g, " ")} (
                {formState.video_style.tts_speaking_rate.toFixed(2)}x)
              </span>
            </div>
            <div className="flex justify-between gap-2">
              <span className="text-foreground-muted">Music &amp; subtitles</span>
              <span className="font-medium text-foreground">
                {formState.video_style.music_mood} ·{" "}
                {formState.video_style.subtitles_enabled ? "captions on" : "captions off"}
              </span>
            </div>
          </CardContent>
        </Card>

        {/* 5. Automation */}
        <Card>
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle>5. Automation &amp; quotas</CardTitle>
              {!disabled && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => onEditStep(4)}
                  className="h-8 text-xs"
                >
                  <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Edit</span>
                </Button>
              )}
            </div>
          </CardHeader>
          <CardContent className="space-y-2 text-xs">
            <div className="flex justify-between gap-2">
              <span className="text-foreground-muted">Operating mode</span>
              <span className="font-semibold text-foreground">
                {AUTOMATION_MODE_LABELS[formState.automation.automation_mode]}
              </span>
            </div>
            <div className="flex justify-between gap-2">
              <span className="text-foreground-muted">Auto-generate / Auto-publish</span>
              <span className="font-medium text-foreground">
                {formState.automation.auto_generate ? "On" : "Off"} /{" "}
                {formState.automation.auto_publish ? "On" : "Off"}
              </span>
            </div>
            <div className="flex justify-between gap-2">
              <span className="text-foreground-muted">Manual approval</span>
              <span className="font-medium text-foreground">
                {formState.automation.require_manual_review ? "Required" : "Bypassed"}
              </span>
            </div>
            <div className="flex justify-between gap-2">
              <span className="text-foreground-muted">Daily target / cap</span>
              <span className="font-mono font-medium text-foreground">
                {formState.automation.daily_target} target ·{" "}
                {formState.automation.daily_generation_limit} max/day
              </span>
            </div>
          </CardContent>
        </Card>

        {/* 6. Weekly Schedule */}
        <Card>
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle>6. Weekly schedule</CardTitle>
              {!disabled && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => onEditStep(5)}
                  className="h-8 text-xs"
                >
                  <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Edit</span>
                </Button>
              )}
            </div>
          </CardHeader>
          <CardContent className="space-y-2.5 text-xs">
            <p className="text-foreground-secondary">
              {enabledSlots.length} enabled slot{enabledSlots.length === 1 ? "" : "s"} (
              {formState.schedule.slots.length} total) in{" "}
              <span className="font-mono">{formState.audience.timezone}</span>.
            </p>
            {enabledSlots.length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {enabledSlots.slice(0, 8).map((slot) => (
                  <Badge key={slot.localId} variant="outline">
                    {WEEKDAY_SHORT_LABELS[slot.day_of_week]} {slot.slot_time_local}
                  </Badge>
                ))}
                {enabledSlots.length > 8 && (
                  <Badge variant="outline">+{enabledSlots.length - 8} more</Badge>
                )}
              </div>
            )}
            {scheduleResponse && scheduleResponse.next_scheduled_previews[0] && (
              <p className="font-mono text-[11px] text-foreground-muted">
                Next UTC:{" "}
                {formatUtcInstant(scheduleResponse.next_scheduled_previews[0].scheduled_utc)}
              </p>
            )}
          </CardContent>
        </Card>

        {/* 7. Publishing Platforms */}
        <Card>
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle>7. Publishing platforms</CardTitle>
              {!disabled && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => onEditStep(6)}
                  className="h-8 text-xs"
                >
                  <Edit3 className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Edit</span>
                </Button>
              )}
            </div>
          </CardHeader>
          <CardContent className="space-y-2 text-xs">
            {activeDestinations.length === 0 ? (
              <p className="text-foreground-muted">
                No publishing destinations configured yet. You can add YouTube Shorts and Facebook
                Reels at any time.
              </p>
            ) : (
              <ul className="space-y-2">
                {activeDestinations.map((dest) => {
                  const badge = formatDestinationStatusBadge(dest.status, dest.oauth_connected);
                  return (
                    <li
                      key={dest.id}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-border bg-background px-3 py-2"
                    >
                      <div className="flex items-center gap-2">
                        {dest.platform === "youtube" ? (
                          <YouTubeIcon className="h-4 w-4 shrink-0" />
                        ) : (
                          <FacebookIcon className="h-4 w-4 shrink-0" />
                        )}
                        <span className="font-medium text-foreground">{dest.display_name}</span>
                        <span className="font-mono text-[11px] text-foreground-muted">
                          {dest.daily_publish_limit}/day
                        </span>
                      </div>
                      <Badge variant={badge.variant}>{badge.label}</Badge>
                    </li>
                  );
                })}
              </ul>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Server-Reported Execution Readiness */}
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <ShieldCheck className="h-4 w-4 text-accent" aria-hidden="true" />
              <CardTitle>Execution readiness</CardTitle>
            </div>
            <Badge variant={readiness?.can_auto_publish_now ? "success" : "warning"}>
              {readiness?.can_auto_publish_now ? "Ready to publish" : "Not publishing live"}
            </Badge>
          </div>
          <CardDescription>
            Server-verified 5-gate publishing safety evaluation separating saved preferences from
            live execution capability.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {readiness ? (
            <>
              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
                {[
                  { label: "Channel active", ok: readiness.channel_active },
                  { label: "Auto-generate enabled", ok: readiness.automation_configured },
                  { label: "Enabled schedule slots", ok: readiness.active_schedule_slots > 0 },
                  { label: "Connected destinations", ok: readiness.connected_destinations > 0 },
                ].map((gate) => (
                  <div
                    key={gate.label}
                    className="flex items-center gap-2 rounded-xl border border-border bg-background px-3 py-2.5 text-xs"
                  >
                    {gate.ok ? (
                      <CheckCircle2
                        className="h-4 w-4 shrink-0 text-[var(--vf-success-fg)]"
                        aria-hidden="true"
                      />
                    ) : (
                      <XCircle
                        className="h-4 w-4 shrink-0 text-foreground-muted"
                        aria-hidden="true"
                      />
                    )}
                    <span className="font-medium text-foreground">{gate.label}</span>
                  </div>
                ))}
              </div>

              {readiness.blocking_reasons.length > 0 && (
                <div className="space-y-2 rounded-xl border border-border bg-surface-secondary/35 p-3.5">
                  <p className="text-xs font-semibold text-foreground">
                    Current blocking reasons ({readiness.blocking_reasons.length})
                  </p>
                  <ul className="space-y-1.5 text-xs text-foreground-secondary">
                    {readiness.blocking_reasons.map((reason) => (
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
            </>
          ) : (
            <p className="text-xs text-foreground-muted">
              Server execution readiness data is loading.
            </p>
          )}

          {canActivateDraft && (
            <Alert variant="info" title="Ready to activate this draft?">
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                <p className="text-xs leading-relaxed">
                  You may leave this channel safely in <strong>Draft</strong> or explicitly activate
                  it now. Activating locks the URL slug permanently and does <strong>not</strong>{" "}
                  start unavailable AI or publishing workers.
                </p>
                <Button
                  type="button"
                  variant="primary"
                  size="sm"
                  onClick={onRequestActivate}
                  className="min-h-[40px] shrink-0"
                >
                  <Rocket className="h-4 w-4" aria-hidden="true" />
                  <span>Activate Channel</span>
                </Button>
              </div>
            </Alert>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
