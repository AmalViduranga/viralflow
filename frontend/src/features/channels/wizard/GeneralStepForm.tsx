import { Lock, ShieldCheck } from "lucide-react";
import { useId } from "react";

import { Alert, Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui";
import { getChannelInitials, getValidHexAccent } from "@/features/channels/channelFormatters";
import {
  BRAND_ACCENT_PRESETS,
  slugifyChannelName,
} from "@/features/channels/wizard/channelCatalogs";
import type { FieldErrorMap, GeneralFormState } from "@/features/channels/wizard/wizardConfig";
import { cn } from "@/lib/cn";

export interface GeneralStepFormProps {
  readonly value: GeneralFormState;
  readonly errors: FieldErrorMap;
  readonly slugLocked: boolean;
  readonly slugManuallyEdited: boolean;
  readonly isCreateMode: boolean;
  readonly disabled: boolean;
  readonly onChange: (next: GeneralFormState, options?: { manualSlug?: boolean }) => void;
}

export function GeneralStepForm({
  value,
  errors,
  slugLocked,
  slugManuallyEdited,
  isCreateMode,
  disabled,
  onChange,
}: GeneralStepFormProps) {
  const nameId = useId();
  const slugId = useId();
  const descId = useId();
  const taglineId = useId();
  const accentId = useId();
  const watermarkId = useId();
  const voiceId = useId();

  const accentPreview = getValidHexAccent(value.accent_color) ?? "#7443EE";

  function handleDisplayNameChange(nextName: string) {
    const shouldAutoSuggest = !slugLocked && !slugManuallyEdited;
    onChange({
      ...value,
      display_name: nextName,
      slug: shouldAutoSuggest ? slugifyChannelName(nextName) : value.slug,
    });
  }

  function handleSlugChange(nextSlug: string) {
    onChange(
      {
        ...value,
        slug: nextSlug.toLowerCase().replace(/[^a-z0-9-]/g, ""),
      },
      { manualSlug: true },
    );
  }

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader>
          <CardTitle>Channel identity</CardTitle>
          <CardDescription>
            Define the editorial brand name, URL slug, and summary. Each channel maintains fully
            isolated configuration and publishing history.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-5">
          {/* Live initials avatar preview */}
          <div className="flex items-center gap-4 rounded-xl border border-border bg-surface-secondary/40 p-4">
            <div
              aria-hidden="true"
              className="flex h-14 w-14 shrink-0 items-center justify-center rounded-2xl border font-display text-lg font-bold shadow-xs"
              style={{
                borderColor: `${accentPreview}66`,
                backgroundColor: `${accentPreview}1F`,
                color: accentPreview,
              }}
            >
              {getChannelInitials(value.display_name || "VF")}
            </div>
            <div className="min-w-0">
              <p className="truncate font-display text-base font-semibold text-foreground">
                {value.display_name.trim() || "Untitled channel"}
              </p>
              <p className="truncate font-mono text-xs text-foreground-muted">
                /{value.slug.trim() || "channel-slug"}
              </p>
              {value.tagline.trim() && (
                <p className="mt-0.5 truncate text-xs text-foreground-secondary">
                  {value.tagline.trim()}
                </p>
              )}
            </div>
          </div>

          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            {/* Display name */}
            <div className="space-y-1.5">
              <label htmlFor={nameId} className="block text-sm font-medium text-foreground">
                Channel display name <span className="text-[var(--vf-error-fg)]">*</span>
              </label>
              <input
                id={nameId}
                type="text"
                maxLength={100}
                value={value.display_name}
                disabled={disabled}
                onChange={(e) => handleDisplayNameChange(e.target.value)}
                placeholder="e.g. TwistLoop"
                aria-invalid={Boolean(errors.display_name)}
                aria-describedby={errors.display_name ? `${nameId}-err` : undefined}
                className={cn(
                  "flex h-11 w-full rounded-xl border bg-background px-3.5 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-50",
                  errors.display_name ? "border-[var(--vf-error-border)]" : "border-border",
                )}
              />
              {errors.display_name ? (
                <p id={`${nameId}-err`} className="text-xs text-[var(--vf-error-fg)]">
                  {errors.display_name}
                </p>
              ) : (
                <p className="text-xs text-foreground-muted">
                  3–100 characters. Editable across Draft, Active, and Paused states.
                </p>
              )}
            </div>

            {/* Slug */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label htmlFor={slugId} className="block text-sm font-medium text-foreground">
                  Channel slug <span className="text-[var(--vf-error-fg)]">*</span>
                </label>
                {slugLocked && (
                  <span className="inline-flex items-center gap-1 text-[11px] font-medium text-foreground-muted">
                    <Lock className="h-3 w-3" aria-hidden="true" />
                    Locked after activation
                  </span>
                )}
              </div>
              <input
                id={slugId}
                type="text"
                maxLength={64}
                value={value.slug}
                disabled={disabled || slugLocked}
                readOnly={slugLocked}
                onChange={(e) => handleSlugChange(e.target.value)}
                placeholder="e.g. twistloop"
                aria-invalid={Boolean(errors.slug)}
                aria-describedby={errors.slug ? `${slugId}-err` : undefined}
                className={cn(
                  "flex h-11 w-full rounded-xl border bg-background px-3.5 font-mono text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:cursor-not-allowed disabled:opacity-60",
                  errors.slug ? "border-[var(--vf-error-border)]" : "border-border",
                )}
              />
              {errors.slug ? (
                <p id={`${slugId}-err`} className="text-xs text-[var(--vf-error-fg)]">
                  {errors.slug}
                </p>
              ) : (
                <p className="text-xs text-foreground-muted">
                  {slugLocked
                    ? "Slugs are permanently immutable after first activation to protect historical links."
                    : "Lowercase letters, digits, and single hyphens. Editable only while in Draft."}
                </p>
              )}
            </div>
          </div>

          {/* Description */}
          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <label htmlFor={descId} className="block text-sm font-medium text-foreground">
                Description
              </label>
              <span className="text-xs text-foreground-muted">{value.description.length}/500</span>
            </div>
            <textarea
              id={descId}
              rows={3}
              maxLength={500}
              value={value.description}
              disabled={disabled}
              onChange={(e) => onChange({ ...value, description: e.target.value })}
              placeholder="Summarize this brand's editorial angle and vertical short-form format."
              aria-invalid={Boolean(errors.description)}
              className={cn(
                "w-full rounded-xl border bg-background px-3.5 py-2.5 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-50",
                errors.description ? "border-[var(--vf-error-border)]" : "border-border",
              )}
            />
            {errors.description && (
              <p className="text-xs text-[var(--vf-error-fg)]">{errors.description}</p>
            )}
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Brand styling</CardTitle>
          <CardDescription>
            Optional lightweight branding metadata stored with the channel. No binary image uploads
            are required.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-5">
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            {/* Tagline */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <label htmlFor={taglineId} className="block text-sm font-medium text-foreground">
                  Tagline
                </label>
                <span className="text-xs text-foreground-muted">{value.tagline.length}/120</span>
              </div>
              <input
                id={taglineId}
                type="text"
                maxLength={120}
                value={value.tagline}
                disabled={disabled}
                onChange={(e) => onChange({ ...value, tagline: e.target.value })}
                placeholder="e.g. Quick twists in under a minute."
                className="flex h-11 w-full rounded-xl border border-border bg-background px-3.5 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-50"
              />
              {errors.tagline && (
                <p className="text-xs text-[var(--vf-error-fg)]">{errors.tagline}</p>
              )}
            </div>

            {/* Watermark text */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <label htmlFor={watermarkId} className="block text-sm font-medium text-foreground">
                  Watermark handle
                </label>
                <span className="text-xs text-foreground-muted">
                  {value.watermark_text.length}/40
                </span>
              </div>
              <input
                id={watermarkId}
                type="text"
                maxLength={40}
                value={value.watermark_text}
                disabled={disabled}
                onChange={(e) => onChange({ ...value, watermark_text: e.target.value })}
                placeholder="e.g. @twistloop"
                className="flex h-11 w-full rounded-xl border border-border bg-background px-3.5 font-mono text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-50"
              />
              {errors.watermark_text && (
                <p className="text-xs text-[var(--vf-error-fg)]">{errors.watermark_text}</p>
              )}
            </div>
          </div>

          {/* Accent color */}
          <div className="space-y-2">
            <label htmlFor={accentId} className="block text-sm font-medium text-foreground">
              Brand accent color
            </label>
            <div className="flex flex-wrap items-center gap-2">
              {BRAND_ACCENT_PRESETS.map((hex) => {
                const selected = value.accent_color.toUpperCase() === hex;
                return (
                  <button
                    key={hex}
                    type="button"
                    disabled={disabled}
                    aria-label={`Select accent color ${hex}`}
                    aria-pressed={selected}
                    onClick={() => onChange({ ...value, accent_color: hex })}
                    className={cn(
                      "flex h-9 w-9 cursor-pointer items-center justify-center rounded-lg border-2 transition-transform hover:scale-105 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]",
                      selected ? "border-foreground" : "border-transparent",
                    )}
                    style={{ backgroundColor: hex }}
                  />
                );
              })}
              <input
                id={accentId}
                type="text"
                maxLength={7}
                value={value.accent_color}
                disabled={disabled}
                onChange={(e) => onChange({ ...value, accent_color: e.target.value })}
                placeholder="#7443EE"
                className="h-9 w-28 rounded-lg border border-border bg-background px-2.5 font-mono text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              />
            </div>
            {errors.accent_color && (
              <p className="text-xs text-[var(--vf-error-fg)]">{errors.accent_color}</p>
            )}
          </div>

          {/* Brand voice summary */}
          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <label htmlFor={voiceId} className="block text-sm font-medium text-foreground">
                Brand voice summary
              </label>
              <span className="text-xs text-foreground-muted">
                {value.brand_voice_summary.length}/280
              </span>
            </div>
            <textarea
              id={voiceId}
              rows={2}
              maxLength={280}
              value={value.brand_voice_summary}
              disabled={disabled}
              onChange={(e) => onChange({ ...value, brand_voice_summary: e.target.value })}
              placeholder="Concise guidance on pacing, vocabulary, and personality."
              className="w-full rounded-xl border border-border bg-background px-3.5 py-2.5 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-50"
            />
            {errors.brand_voice_summary && (
              <p className="text-xs text-[var(--vf-error-fg)]">{errors.brand_voice_summary}</p>
            )}
          </div>
        </CardContent>
      </Card>

      {isCreateMode && (
        <Alert variant="info" title="Safe draft defaults">
          <div className="flex items-start gap-2">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
            <span>
              Saving this step creates your channel in <strong>Draft</strong> status with automatic
              generation and publishing disabled and manual review required.
            </span>
          </div>
        </Alert>
      )}
    </div>
  );
}
