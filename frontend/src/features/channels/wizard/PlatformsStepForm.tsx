import {
  AlertTriangle,
  CheckCircle2,
  Loader2,
  Plus,
  RefreshCw,
  Save,
  ShieldCheck,
  Unlink,
} from "lucide-react";
import { useId, useState } from "react";

import {
  Alert,
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  ConfirmDialog,
} from "@/components/ui";
import { formatDestinationStatusBadge } from "@/features/channels/channelFormatters";
import { FacebookIcon, YouTubeIcon } from "@/features/channels/PlatformBadges";
import {
  type FacebookDestinationFormState,
  type FieldErrorMap,
  type YouTubeDestinationFormState,
} from "@/features/channels/wizard/wizardConfig";
import type {
  ChannelDestinationResponse,
  FacebookPrivacy,
  SupportedPlatform,
  YouTubeCategoryId,
  YouTubePrivacy,
} from "@/types/channels";

const YOUTUBE_CATEGORY_OPTIONS: readonly { value: YouTubeCategoryId; label: string }[] = [
  { value: "24", label: "Entertainment (24)" },
  { value: "23", label: "Comedy (23)" },
  { value: "22", label: "People & Blogs (22)" },
  { value: "27", label: "Education (27)" },
  { value: "28", label: "Science & Technology (28)" },
];

export interface PlatformCardRuntimeState {
  readonly configured: boolean;
  readonly dirty: boolean;
  readonly saving: boolean;
  readonly error: string | null;
  readonly versionConflict: boolean;
  readonly notice: string | null;
  readonly fieldErrors: FieldErrorMap;
}

export interface PlatformsStepFormProps {
  readonly youtube: YouTubeDestinationFormState;
  readonly facebook: FacebookDestinationFormState;
  readonly youtubeState: PlatformCardRuntimeState;
  readonly facebookState: PlatformCardRuntimeState;
  readonly historicalDisconnected: readonly ChannelDestinationResponse[];
  readonly disabled: boolean;
  readonly onChangeYouTube: (next: YouTubeDestinationFormState) => void;
  readonly onChangeFacebook: (next: FacebookDestinationFormState) => void;
  readonly onStartConfigure: (platform: SupportedPlatform) => void;
  readonly onSavePlatform: (platform: SupportedPlatform) => void;
  readonly onDisconnectPlatform: (platform: SupportedPlatform, reason?: string) => void;
  readonly onReloadDestinations: () => void;
}

function getPlatformStatusBadge(
  configured: boolean,
  status: string | null,
  oauthConnected: boolean,
  lastErrorCode: string | null,
) {
  if (!configured || !status) {
    return { label: "Not configured", variant: "outline" as const };
  }
  if (lastErrorCode && status !== "disconnected") {
    return { label: "Error", variant: "error" as const };
  }
  if (oauthConnected && status === "active") {
    return { label: "Connected", variant: "success" as const };
  }
  if (status === "pending") {
    return { label: "Pending authorization", variant: "info" as const };
  }
  return formatDestinationStatusBadge(status, oauthConnected);
}

export function PlatformsStepForm({
  youtube,
  facebook,
  youtubeState,
  facebookState,
  historicalDisconnected,
  disabled,
  onChangeYouTube,
  onChangeFacebook,
  onStartConfigure,
  onSavePlatform,
  onDisconnectPlatform,
  onReloadDestinations,
}: PlatformsStepFormProps) {
  const ytNameId = useId();
  const ytHandleId = useId();
  const ytLimitId = useId();
  const ytPrivacyId = useId();
  const ytCatId = useId();

  const fbNameId = useId();
  const fbHandleId = useId();
  const fbLimitId = useId();
  const fbPrivacyId = useId();

  const [disconnectTarget, setDisconnectTarget] = useState<SupportedPlatform | null>(null);
  const [disconnectReason, setDisconnectReason] = useState("");

  const ytBadge = getPlatformStatusBadge(
    youtubeState.configured,
    youtube.status,
    youtube.oauth_connected,
    youtube.last_error_code,
  );
  const fbBadge = getPlatformStatusBadge(
    facebookState.configured,
    facebook.status,
    facebook.oauth_connected,
    facebook.last_error_code,
  );

  function handleConfirmDisconnect() {
    if (!disconnectTarget) return;
    const target = disconnectTarget;
    const reason = disconnectReason.trim() || undefined;
    setDisconnectTarget(null);
    setDisconnectReason("");
    onDisconnectPlatform(target, reason);
  }

  return (
    <div className="space-y-6">
      {/* Honest Pre-OAuth Safety Banner */}
      <Alert variant="info" title="Pre-OAuth destination configuration">
        <div className="flex items-start gap-2">
          <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <span className="text-xs leading-relaxed">
            Configure non-sensitive publishing preferences for YouTube Shorts and Facebook Reels
            independently. Official OAuth authorization is not yet enabled—new destinations are
            saved strictly in <strong>Pending authorization</strong> status without requesting
            tokens or connecting external accounts.
          </span>
        </div>
      </Alert>

      <div className="grid grid-cols-1 gap-6 xl:grid-cols-2">
        {/* YouTube Shorts Card */}
        <Card>
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2.5">
                <span className="flex h-9 w-9 items-center justify-center rounded-xl border border-border bg-surface-secondary">
                  <YouTubeIcon className="h-5 w-5" />
                </span>
                <div>
                  <CardTitle>YouTube Shorts</CardTitle>
                  <CardDescription>9:16 vertical Shorts publishing defaults</CardDescription>
                </div>
              </div>
              <Badge variant={ytBadge.variant}>{ytBadge.label}</Badge>
            </div>
          </CardHeader>
          <CardContent className="space-y-4">
            {youtubeState.error && (
              <Alert variant="error" title="YouTube Shorts save failed">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span>{youtubeState.error}</span>
                  {youtubeState.versionConflict ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="secondary"
                      onClick={onReloadDestinations}
                    >
                      <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>Reload destinations</span>
                    </Button>
                  ) : (
                    <Button
                      type="button"
                      size="sm"
                      variant="secondary"
                      disabled={disabled || youtubeState.saving}
                      onClick={() => onSavePlatform("youtube")}
                    >
                      Retry YouTube save
                    </Button>
                  )}
                </div>
              </Alert>
            )}

            {youtubeState.notice && !youtubeState.error && (
              <Alert variant="success" title="YouTube Shorts saved">
                <div className="flex items-center gap-1.5 text-xs">
                  <CheckCircle2 className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  <span>{youtubeState.notice}</span>
                </div>
              </Alert>
            )}

            {!youtubeState.configured ? (
              <div className="space-y-3 rounded-xl border border-dashed border-border bg-surface-secondary/20 p-5 text-center">
                <p className="text-sm font-medium text-foreground">YouTube Shorts not configured</p>
                <p className="text-xs text-foreground-secondary">
                  Register a pending YouTube Shorts destination with daily publish limits, privacy,
                  and audience disclosure defaults.
                </p>
                <Button
                  type="button"
                  variant="secondary"
                  disabled={disabled}
                  onClick={() => onStartConfigure("youtube")}
                  className="min-h-[40px]"
                >
                  <Plus className="h-4 w-4" aria-hidden="true" />
                  <span>Configure YouTube Shorts</span>
                </Button>
              </div>
            ) : (
              <div className="space-y-4">
                {youtube.last_error_code && (
                  <Alert variant="warning" title="Last destination error">
                    Code: <span className="font-mono">{youtube.last_error_code}</span>
                  </Alert>
                )}

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div className="space-y-1.5">
                    <label htmlFor={ytNameId} className="block text-xs font-medium text-foreground">
                      Destination label <span className="text-[var(--vf-error-fg)]">*</span>
                    </label>
                    <input
                      id={ytNameId}
                      type="text"
                      maxLength={100}
                      value={youtube.display_name}
                      disabled={disabled || youtubeState.saving}
                      onChange={(e) =>
                        onChangeYouTube({ ...youtube, display_name: e.target.value })
                      }
                      className="flex h-10 w-full rounded-xl border border-border bg-background px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                    />
                    {youtubeState.fieldErrors.display_name && (
                      <p className="text-xs text-[var(--vf-error-fg)]">
                        {youtubeState.fieldErrors.display_name}
                      </p>
                    )}
                  </div>

                  <div className="space-y-1.5">
                    <label
                      htmlFor={ytHandleId}
                      className="block text-xs font-medium text-foreground"
                    >
                      Channel handle (optional)
                    </label>
                    <input
                      id={ytHandleId}
                      type="text"
                      maxLength={100}
                      placeholder="@twistloop"
                      value={youtube.external_handle}
                      disabled={disabled || youtubeState.saving}
                      onChange={(e) =>
                        onChangeYouTube({ ...youtube, external_handle: e.target.value })
                      }
                      className="flex h-10 w-full rounded-xl border border-border bg-background px-3 font-mono text-xs text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                    />
                  </div>
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                  <div className="space-y-1.5">
                    <label
                      htmlFor={ytLimitId}
                      className="block text-xs font-medium text-foreground"
                    >
                      Daily publish limit (1–10)
                    </label>
                    <input
                      id={ytLimitId}
                      type="number"
                      min={1}
                      max={10}
                      value={youtube.daily_publish_limit}
                      disabled={disabled || youtubeState.saving}
                      onChange={(e) =>
                        onChangeYouTube({
                          ...youtube,
                          daily_publish_limit: Number(e.target.value) || 1,
                        })
                      }
                      className="flex h-10 w-full rounded-xl border border-border bg-background px-3 font-mono text-sm text-foreground"
                    />
                  </div>

                  <div className="space-y-1.5">
                    <label
                      htmlFor={ytPrivacyId}
                      className="block text-xs font-medium text-foreground"
                    >
                      Default privacy
                    </label>
                    <select
                      id={ytPrivacyId}
                      value={youtube.default_privacy}
                      disabled={disabled || youtubeState.saving}
                      onChange={(e) =>
                        onChangeYouTube({
                          ...youtube,
                          default_privacy: e.target.value as YouTubePrivacy,
                        })
                      }
                      className="h-10 w-full cursor-pointer rounded-xl border border-border bg-background px-2.5 text-xs text-foreground"
                    >
                      <option value="private">Private (safest)</option>
                      <option value="unlisted">Unlisted</option>
                      <option value="public">Public</option>
                    </select>
                  </div>

                  <div className="space-y-1.5">
                    <label htmlFor={ytCatId} className="block text-xs font-medium text-foreground">
                      Category
                    </label>
                    <select
                      id={ytCatId}
                      value={youtube.default_category_id}
                      disabled={disabled || youtubeState.saving}
                      onChange={(e) =>
                        onChangeYouTube({
                          ...youtube,
                          default_category_id: e.target.value as YouTubeCategoryId | "",
                        })
                      }
                      className="h-10 w-full cursor-pointer rounded-xl border border-border bg-background px-2.5 text-xs text-foreground"
                    >
                      <option value="">Default</option>
                      {YOUTUBE_CATEGORY_OPTIONS.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                {/* YouTube-specific toggles */}
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  {youtube.destinationId && (
                    <label className="flex min-h-[40px] cursor-pointer items-center gap-2.5 rounded-xl border border-border bg-background px-3 py-2 text-xs text-foreground">
                      <input
                        type="checkbox"
                        checked={youtube.enabled}
                        disabled={disabled || youtubeState.saving}
                        onChange={(e) => onChangeYouTube({ ...youtube, enabled: e.target.checked })}
                        className="h-4 w-4 accent-[var(--vf-primary)]"
                      />
                      <span>Destination enabled</span>
                    </label>
                  )}

                  <label className="flex min-h-[40px] cursor-pointer items-center gap-2.5 rounded-xl border border-border bg-background px-3 py-2 text-xs text-foreground">
                    <input
                      type="checkbox"
                      checked={youtube.auto_publish}
                      disabled={disabled || youtubeState.saving}
                      onChange={(e) =>
                        onChangeYouTube({ ...youtube, auto_publish: e.target.checked })
                      }
                      className="h-4 w-4 accent-[var(--vf-primary)]"
                    />
                    <span>Allow auto-publish (post-OAuth)</span>
                  </label>

                  <label className="flex min-h-[40px] cursor-pointer items-center gap-2.5 rounded-xl border border-border bg-background px-3 py-2 text-xs text-foreground">
                    <input
                      type="checkbox"
                      checked={youtube.made_for_kids}
                      disabled={disabled || youtubeState.saving}
                      onChange={(e) =>
                        onChangeYouTube({ ...youtube, made_for_kids: e.target.checked })
                      }
                      className="h-4 w-4 accent-[var(--vf-primary)]"
                    />
                    <span>Made for kids</span>
                  </label>

                  <label className="flex min-h-[40px] cursor-pointer items-center gap-2.5 rounded-xl border border-border bg-background px-3 py-2 text-xs text-foreground">
                    <input
                      type="checkbox"
                      checked={youtube.notify_subscribers}
                      disabled={disabled || youtubeState.saving}
                      onChange={(e) =>
                        onChangeYouTube({ ...youtube, notify_subscribers: e.target.checked })
                      }
                      className="h-4 w-4 accent-[var(--vf-primary)]"
                    />
                    <span>Notify subscribers</span>
                  </label>

                  <label className="flex min-h-[40px] cursor-pointer items-center gap-2.5 rounded-xl border border-border bg-background px-3 py-2 text-xs text-foreground">
                    <input
                      type="checkbox"
                      checked={youtube.allow_comments}
                      disabled={disabled || youtubeState.saving}
                      onChange={(e) =>
                        onChangeYouTube({ ...youtube, allow_comments: e.target.checked })
                      }
                      className="h-4 w-4 accent-[var(--vf-primary)]"
                    />
                    <span>Allow comments</span>
                  </label>
                </div>

                {/* Card footer actions */}
                <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/70 pt-3">
                  {youtube.destinationId && !disabled ? (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={youtubeState.saving}
                      onClick={() => setDisconnectTarget("youtube")}
                      className="min-h-[36px] text-xs text-[var(--vf-error-fg)]"
                    >
                      <Unlink className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>Disconnect locally</span>
                    </Button>
                  ) : (
                    <span className="text-[11px] text-foreground-muted">
                      OAuth connection available in a future milestone
                    </span>
                  )}

                  {!disabled && (
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      disabled={youtubeState.saving}
                      onClick={() => onSavePlatform("youtube")}
                      className="min-h-[38px]"
                    >
                      {youtubeState.saving ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                      ) : (
                        <Save className="h-3.5 w-3.5" aria-hidden="true" />
                      )}
                      <span>
                        {youtube.destinationId ? "Save YouTube Shorts" : "Add YouTube Shorts"}
                      </span>
                    </Button>
                  )}
                </div>
              </div>
            )}
          </CardContent>
        </Card>

        {/* Facebook Reels Card */}
        <Card>
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2.5">
                <span className="flex h-9 w-9 items-center justify-center rounded-xl border border-border bg-surface-secondary">
                  <FacebookIcon className="h-5 w-5" />
                </span>
                <div>
                  <CardTitle>Facebook Reels</CardTitle>
                  <CardDescription>9:16 vertical Reels publishing defaults</CardDescription>
                </div>
              </div>
              <Badge variant={fbBadge.variant}>{fbBadge.label}</Badge>
            </div>
          </CardHeader>
          <CardContent className="space-y-4">
            {facebookState.error && (
              <Alert variant="error" title="Facebook Reels save failed">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span>{facebookState.error}</span>
                  {facebookState.versionConflict ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="secondary"
                      onClick={onReloadDestinations}
                    >
                      <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>Reload destinations</span>
                    </Button>
                  ) : (
                    <Button
                      type="button"
                      size="sm"
                      variant="secondary"
                      disabled={disabled || facebookState.saving}
                      onClick={() => onSavePlatform("facebook")}
                    >
                      Retry Facebook save
                    </Button>
                  )}
                </div>
              </Alert>
            )}

            {facebookState.notice && !facebookState.error && (
              <Alert variant="success" title="Facebook Reels saved">
                <div className="flex items-center gap-1.5 text-xs">
                  <CheckCircle2 className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  <span>{facebookState.notice}</span>
                </div>
              </Alert>
            )}

            {!facebookState.configured ? (
              <div className="space-y-3 rounded-xl border border-dashed border-border bg-surface-secondary/20 p-5 text-center">
                <p className="text-sm font-medium text-foreground">Facebook Reels not configured</p>
                <p className="text-xs text-foreground-secondary">
                  Register a pending Facebook Reels destination with daily publish limits, privacy,
                  remix, and crossposting preferences.
                </p>
                <Button
                  type="button"
                  variant="secondary"
                  disabled={disabled}
                  onClick={() => onStartConfigure("facebook")}
                  className="min-h-[40px]"
                >
                  <Plus className="h-4 w-4" aria-hidden="true" />
                  <span>Configure Facebook Reels</span>
                </Button>
              </div>
            ) : (
              <div className="space-y-4">
                {facebook.last_error_code && (
                  <Alert variant="warning" title="Last destination error">
                    Code: <span className="font-mono">{facebook.last_error_code}</span>
                  </Alert>
                )}

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div className="space-y-1.5">
                    <label htmlFor={fbNameId} className="block text-xs font-medium text-foreground">
                      Destination label <span className="text-[var(--vf-error-fg)]">*</span>
                    </label>
                    <input
                      id={fbNameId}
                      type="text"
                      maxLength={100}
                      value={facebook.display_name}
                      disabled={disabled || facebookState.saving}
                      onChange={(e) =>
                        onChangeFacebook({ ...facebook, display_name: e.target.value })
                      }
                      className="flex h-10 w-full rounded-xl border border-border bg-background px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                    />
                    {facebookState.fieldErrors.display_name && (
                      <p className="text-xs text-[var(--vf-error-fg)]">
                        {facebookState.fieldErrors.display_name}
                      </p>
                    )}
                  </div>

                  <div className="space-y-1.5">
                    <label
                      htmlFor={fbHandleId}
                      className="block text-xs font-medium text-foreground"
                    >
                      Page handle (optional)
                    </label>
                    <input
                      id={fbHandleId}
                      type="text"
                      maxLength={100}
                      placeholder="twistloop.official"
                      value={facebook.external_handle}
                      disabled={disabled || facebookState.saving}
                      onChange={(e) =>
                        onChangeFacebook({ ...facebook, external_handle: e.target.value })
                      }
                      className="flex h-10 w-full rounded-xl border border-border bg-background px-3 font-mono text-xs text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                    />
                  </div>
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div className="space-y-1.5">
                    <label
                      htmlFor={fbLimitId}
                      className="block text-xs font-medium text-foreground"
                    >
                      Daily publish limit (1–10)
                    </label>
                    <input
                      id={fbLimitId}
                      type="number"
                      min={1}
                      max={10}
                      value={facebook.daily_publish_limit}
                      disabled={disabled || facebookState.saving}
                      onChange={(e) =>
                        onChangeFacebook({
                          ...facebook,
                          daily_publish_limit: Number(e.target.value) || 1,
                        })
                      }
                      className="flex h-10 w-full rounded-xl border border-border bg-background px-3 font-mono text-sm text-foreground"
                    />
                  </div>

                  <div className="space-y-1.5">
                    <label
                      htmlFor={fbPrivacyId}
                      className="block text-xs font-medium text-foreground"
                    >
                      Default privacy
                    </label>
                    <select
                      id={fbPrivacyId}
                      value={facebook.default_privacy}
                      disabled={disabled || facebookState.saving}
                      onChange={(e) =>
                        onChangeFacebook({
                          ...facebook,
                          default_privacy: e.target.value as FacebookPrivacy,
                        })
                      }
                      className="h-10 w-full cursor-pointer rounded-xl border border-border bg-background px-2.5 text-xs text-foreground"
                    >
                      <option value="private">Private (safest)</option>
                      <option value="public">Public</option>
                    </select>
                  </div>
                </div>

                {/* Facebook-specific toggles */}
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  {facebook.destinationId && (
                    <label className="flex min-h-[40px] cursor-pointer items-center gap-2.5 rounded-xl border border-border bg-background px-3 py-2 text-xs text-foreground">
                      <input
                        type="checkbox"
                        checked={facebook.enabled}
                        disabled={disabled || facebookState.saving}
                        onChange={(e) =>
                          onChangeFacebook({ ...facebook, enabled: e.target.checked })
                        }
                        className="h-4 w-4 accent-[var(--vf-primary)]"
                      />
                      <span>Destination enabled</span>
                    </label>
                  )}

                  <label className="flex min-h-[40px] cursor-pointer items-center gap-2.5 rounded-xl border border-border bg-background px-3 py-2 text-xs text-foreground">
                    <input
                      type="checkbox"
                      checked={facebook.auto_publish}
                      disabled={disabled || facebookState.saving}
                      onChange={(e) =>
                        onChangeFacebook({ ...facebook, auto_publish: e.target.checked })
                      }
                      className="h-4 w-4 accent-[var(--vf-primary)]"
                    />
                    <span>Allow auto-publish (post-OAuth)</span>
                  </label>

                  <label className="flex min-h-[40px] cursor-pointer items-center gap-2.5 rounded-xl border border-border bg-background px-3 py-2 text-xs text-foreground">
                    <input
                      type="checkbox"
                      checked={facebook.allow_comments}
                      disabled={disabled || facebookState.saving}
                      onChange={(e) =>
                        onChangeFacebook({ ...facebook, allow_comments: e.target.checked })
                      }
                      className="h-4 w-4 accent-[var(--vf-primary)]"
                    />
                    <span>Allow comments</span>
                  </label>

                  <label className="flex min-h-[40px] cursor-pointer items-center gap-2.5 rounded-xl border border-border bg-background px-3 py-2 text-xs text-foreground">
                    <input
                      type="checkbox"
                      checked={facebook.allow_remix}
                      disabled={disabled || facebookState.saving}
                      onChange={(e) =>
                        onChangeFacebook({ ...facebook, allow_remix: e.target.checked })
                      }
                      className="h-4 w-4 accent-[var(--vf-primary)]"
                    />
                    <span>Allow remix</span>
                  </label>

                  <label className="flex min-h-[40px] cursor-pointer items-center gap-2.5 rounded-xl border border-border bg-background px-3 py-2 text-xs text-foreground">
                    <input
                      type="checkbox"
                      checked={facebook.crosspost_to_feed}
                      disabled={disabled || facebookState.saving}
                      onChange={(e) =>
                        onChangeFacebook({ ...facebook, crosspost_to_feed: e.target.checked })
                      }
                      className="h-4 w-4 accent-[var(--vf-primary)]"
                    />
                    <span>Crosspost to Feed</span>
                  </label>
                </div>

                {/* Card footer actions */}
                <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/70 pt-3">
                  {facebook.destinationId && !disabled ? (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={facebookState.saving}
                      onClick={() => setDisconnectTarget("facebook")}
                      className="min-h-[36px] text-xs text-[var(--vf-error-fg)]"
                    >
                      <Unlink className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>Disconnect locally</span>
                    </Button>
                  ) : (
                    <span className="text-[11px] text-foreground-muted">
                      OAuth connection available in a future milestone
                    </span>
                  )}

                  {!disabled && (
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      disabled={facebookState.saving}
                      onClick={() => onSavePlatform("facebook")}
                      className="min-h-[38px]"
                    >
                      {facebookState.saving ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                      ) : (
                        <Save className="h-3.5 w-3.5" aria-hidden="true" />
                      )}
                      <span>
                        {facebook.destinationId ? "Save Facebook Reels" : "Add Facebook Reels"}
                      </span>
                    </Button>
                  )}
                </div>
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Preserved Historical Disconnected Destinations */}
      {historicalDisconnected.length > 0 && (
        <Card>
          <CardHeader>
            <div className="flex items-center gap-2">
              <AlertTriangle className="h-4 w-4 text-foreground-muted" aria-hidden="true" />
              <CardTitle>Disconnected destination history</CardTitle>
            </div>
            <CardDescription>
              Historical destination records are preserved for audit traceability and never
              permanently deleted.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <ul className="divide-y divide-border/70 rounded-xl border border-border bg-background">
              {historicalDisconnected.map((item) => (
                <li
                  key={item.id}
                  className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 text-xs"
                >
                  <div className="flex items-center gap-2">
                    <span className="font-medium text-foreground">{item.display_name}</span>
                    {item.external_handle && (
                      <span className="font-mono text-foreground-muted">
                        {item.external_handle}
                      </span>
                    )}
                  </div>
                  <Badge variant="default">Disconnected</Badge>
                </li>
              ))}
            </ul>
          </CardContent>
        </Card>
      )}

      <ConfirmDialog
        open={Boolean(disconnectTarget)}
        title={`Disconnect ${disconnectTarget === "youtube" ? "YouTube Shorts" : "Facebook Reels"} locally?`}
        description="This disconnects the local destination configuration in ViralFlow and disables destination auto-publishing while preserving historical records. External platform revocation is not performed."
        confirmLabel="Disconnect locally"
        variant="danger"
        onCancel={() => {
          setDisconnectTarget(null);
          setDisconnectReason("");
        }}
        onConfirm={handleConfirmDisconnect}
      >
        <div className="space-y-1.5">
          <label
            htmlFor="disconnect-reason-input"
            className="block text-xs font-medium text-foreground"
          >
            Optional note (recorded in audit log)
          </label>
          <input
            id="disconnect-reason-input"
            type="text"
            maxLength={200}
            value={disconnectReason}
            onChange={(e) => setDisconnectReason(e.target.value)}
            placeholder="e.g. Switching brand account"
            className="flex h-10 w-full rounded-xl border border-border bg-background px-3 text-sm text-foreground"
          />
        </div>
      </ConfirmDialog>
    </div>
  );
}
