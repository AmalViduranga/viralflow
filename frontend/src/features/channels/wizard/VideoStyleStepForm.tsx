import { Film, Mic, Music, Subtitles, Timer } from "lucide-react";
import { useId } from "react";

import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui";
import {
  ASPECT_RATIO_OPTIONS,
  MUSIC_MOOD_OPTIONS,
  NARRATION_STYLE_OPTIONS,
  SUBTITLE_STYLE_OPTIONS,
  TTS_VOICE_PROFILE_OPTIONS,
  VISUAL_STYLE_OPTIONS,
  WATERMARK_POSITION_OPTIONS,
} from "@/features/channels/wizard/channelCatalogs";
import type { FieldErrorMap, VideoStyleFormState } from "@/features/channels/wizard/wizardConfig";
import { cn } from "@/lib/cn";
import type {
  MusicMood,
  NarrationStyle,
  SubtitleStyle,
  TtsVoiceProfile,
  VisualStyle,
} from "@/types/channels";

export interface VideoStyleStepFormProps {
  readonly value: VideoStyleFormState;
  readonly errors: FieldErrorMap;
  readonly disabled: boolean;
  readonly onChange: (next: VideoStyleFormState) => void;
}

export function VideoStyleStepForm({ value, errors, disabled, onChange }: VideoStyleStepFormProps) {
  const minDurId = useId();
  const targetDurId = useId();
  const maxDurId = useId();
  const voiceId = useId();
  const rateId = useId();
  const narrationId = useId();
  const musicMoodId = useId();
  const musicVolId = useId();
  const subtitleStyleId = useId();
  const visualStyleId = useId();

  return (
    <div className="space-y-6">
      {/* Duration & Aspect Ratio */}
      <Card>
        <CardHeader>
          <div className="flex items-center gap-2">
            <Timer className="h-4 w-4 text-accent" aria-hidden="true" />
            <CardTitle>Duration &amp; framing</CardTitle>
          </div>
          <CardDescription>
            Short-form duration bounds for YouTube Shorts and Facebook Reels (15–60 seconds).
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-5">
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <div className="space-y-2">
              <div className="flex items-center justify-between text-xs">
                <label htmlFor={minDurId} className="font-medium text-foreground">
                  Minimum (sec)
                </label>
                <span className="font-mono font-semibold text-accent">
                  {value.min_duration_seconds}s
                </span>
              </div>
              <input
                id={minDurId}
                type="range"
                min={15}
                max={60}
                step={1}
                disabled={disabled}
                value={value.min_duration_seconds}
                onChange={(e) =>
                  onChange({ ...value, min_duration_seconds: Number(e.target.value) })
                }
                className="w-full accent-[var(--vf-primary)]"
              />
            </div>

            <div className="space-y-2">
              <div className="flex items-center justify-between text-xs">
                <label htmlFor={targetDurId} className="font-medium text-foreground">
                  Target (sec)
                </label>
                <span className="font-mono font-semibold text-accent">
                  {value.target_duration_seconds}s
                </span>
              </div>
              <input
                id={targetDurId}
                type="range"
                min={15}
                max={60}
                step={1}
                disabled={disabled}
                value={value.target_duration_seconds}
                onChange={(e) =>
                  onChange({ ...value, target_duration_seconds: Number(e.target.value) })
                }
                className="w-full accent-[var(--vf-primary)]"
              />
            </div>

            <div className="space-y-2">
              <div className="flex items-center justify-between text-xs">
                <label htmlFor={maxDurId} className="font-medium text-foreground">
                  Maximum (sec)
                </label>
                <span className="font-mono font-semibold text-accent">
                  {value.max_duration_seconds}s
                </span>
              </div>
              <input
                id={maxDurId}
                type="range"
                min={15}
                max={60}
                step={1}
                disabled={disabled}
                value={value.max_duration_seconds}
                onChange={(e) =>
                  onChange({ ...value, max_duration_seconds: Number(e.target.value) })
                }
                className="w-full accent-[var(--vf-primary)]"
              />
            </div>
          </div>

          {errors.duration && (
            <p role="alert" className="text-xs text-[var(--vf-error-fg)]">
              {errors.duration}
            </p>
          )}

          {/* Aspect Ratio */}
          <div className="space-y-2 border-t border-border/80 pt-4">
            <p className="text-sm font-medium text-foreground">Aspect ratio</p>
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              {ASPECT_RATIO_OPTIONS.map((option) => (
                <label
                  key={option.value}
                  className="flex cursor-pointer items-start gap-2.5 rounded-xl border border-accent/50 bg-accent-surface p-3.5"
                >
                  <input
                    type="radio"
                    name="aspect_ratio"
                    value={option.value}
                    checked={value.aspect_ratio === option.value}
                    disabled={disabled}
                    onChange={() => onChange({ ...value, aspect_ratio: option.value })}
                    className="mt-0.5 h-4 w-4 accent-[var(--vf-primary)]"
                  />
                  <div>
                    <span className="block text-sm font-semibold text-foreground">
                      {option.label}
                    </span>
                    <span className="block text-xs text-foreground-secondary">
                      {option.description}
                    </span>
                  </div>
                </label>
              ))}
            </div>
          </div>
        </CardContent>
      </Card>

      {/* Voice & Narration */}
      <Card>
        <CardHeader>
          <div className="flex items-center gap-2">
            <Mic className="h-4 w-4 text-accent" aria-hidden="true" />
            <CardTitle>Voice &amp; narration</CardTitle>
          </div>
          <CardDescription>
            Provider-independent voice profile and delivery pacing used when rendering workers are
            connected.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div className="space-y-1.5">
              <label htmlFor={voiceId} className="block text-sm font-medium text-foreground">
                Voice profile
              </label>
              <select
                id={voiceId}
                value={value.tts_voice_profile}
                disabled={disabled}
                onChange={(e) =>
                  onChange({
                    ...value,
                    tts_voice_profile: e.target.value as TtsVoiceProfile | "",
                  })
                }
                className="h-11 w-full cursor-pointer rounded-xl border border-border bg-background px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              >
                <option value="">Default</option>
                {TTS_VOICE_PROFILE_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>

            <div className="space-y-1.5">
              <label htmlFor={narrationId} className="block text-sm font-medium text-foreground">
                Narration style
              </label>
              <select
                id={narrationId}
                value={value.narration_style}
                disabled={disabled}
                onChange={(e) =>
                  onChange({
                    ...value,
                    narration_style: e.target.value as NarrationStyle | "",
                  })
                }
                className="h-11 w-full cursor-pointer rounded-xl border border-border bg-background px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              >
                <option value="">Default</option>
                {NARRATION_STYLE_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div className="space-y-2">
            <div className="flex items-center justify-between text-xs">
              <label htmlFor={rateId} className="font-medium text-foreground">
                Speaking rate
              </label>
              <span className="font-mono font-semibold text-accent">
                {value.tts_speaking_rate.toFixed(2)}x
              </span>
            </div>
            <input
              id={rateId}
              type="range"
              min={0.75}
              max={1.35}
              step={0.05}
              disabled={disabled}
              value={value.tts_speaking_rate}
              onChange={(e) => onChange({ ...value, tts_speaking_rate: Number(e.target.value) })}
              className="w-full accent-[var(--vf-primary)]"
            />
            {errors.tts_speaking_rate && (
              <p className="text-xs text-[var(--vf-error-fg)]">{errors.tts_speaking_rate}</p>
            )}
          </div>
        </CardContent>
      </Card>

      {/* Background music & subtitles */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <div className="flex items-center gap-2">
              <Music className="h-4 w-4 text-accent" aria-hidden="true" />
              <CardTitle>Background music</CardTitle>
            </div>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="space-y-1.5">
              <label htmlFor={musicMoodId} className="block text-sm font-medium text-foreground">
                Music mood
              </label>
              <select
                id={musicMoodId}
                value={value.music_mood}
                disabled={disabled}
                onChange={(e) => onChange({ ...value, music_mood: e.target.value as MusicMood })}
                className="h-11 w-full cursor-pointer rounded-xl border border-border bg-background px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              >
                {MUSIC_MOOD_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>

            {value.music_mood !== "none" && (
              <div className="space-y-2">
                <div className="flex items-center justify-between text-xs">
                  <label htmlFor={musicVolId} className="font-medium text-foreground">
                    Music mix volume
                  </label>
                  <span className="font-mono font-semibold text-accent">
                    {value.music_volume_db} dB
                  </span>
                </div>
                <input
                  id={musicVolId}
                  type="range"
                  min={-30}
                  max={-10}
                  step={1}
                  disabled={disabled}
                  value={value.music_volume_db}
                  onChange={(e) => onChange({ ...value, music_volume_db: Number(e.target.value) })}
                  className="w-full accent-[var(--vf-primary)]"
                />
                {errors.music_volume_db && (
                  <p className="text-xs text-[var(--vf-error-fg)]">{errors.music_volume_db}</p>
                )}
              </div>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <div className="flex items-center gap-2">
              <Subtitles className="h-4 w-4 text-accent" aria-hidden="true" />
              <CardTitle>Subtitles</CardTitle>
            </div>
          </CardHeader>
          <CardContent className="space-y-4">
            <label className="flex min-h-[44px] cursor-pointer items-center gap-3 rounded-xl border border-border bg-background px-3.5 py-2.5">
              <input
                type="checkbox"
                checked={value.subtitles_enabled}
                disabled={disabled}
                onChange={(e) => onChange({ ...value, subtitles_enabled: e.target.checked })}
                className="h-4 w-4 accent-[var(--vf-primary)]"
              />
              <span className="text-sm font-medium text-foreground">Burn-in captions enabled</span>
            </label>

            {value.subtitles_enabled && (
              <>
                <div className="space-y-1.5">
                  <label
                    htmlFor={subtitleStyleId}
                    className="block text-sm font-medium text-foreground"
                  >
                    Subtitle style
                  </label>
                  <select
                    id={subtitleStyleId}
                    value={value.subtitle_style}
                    disabled={disabled}
                    onChange={(e) =>
                      onChange({
                        ...value,
                        subtitle_style: e.target.value as SubtitleStyle | "",
                      })
                    }
                    className="h-11 w-full cursor-pointer rounded-xl border border-border bg-background px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                  >
                    <option value="">Default</option>
                    {SUBTITLE_STYLE_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </div>

                <label className="flex min-h-[44px] cursor-pointer items-center gap-3 rounded-xl border border-border bg-background px-3.5 py-2.5">
                  <input
                    type="checkbox"
                    checked={value.subtitle_highlight_keywords}
                    disabled={disabled}
                    onChange={(e) =>
                      onChange({ ...value, subtitle_highlight_keywords: e.target.checked })
                    }
                    className="h-4 w-4 accent-[var(--vf-primary)]"
                  />
                  <span className="text-sm text-foreground">Highlight key spoken words</span>
                </label>
              </>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Visual style & watermark */}
      <Card>
        <CardHeader>
          <div className="flex items-center gap-2">
            <Film className="h-4 w-4 text-accent" aria-hidden="true" />
            <CardTitle>Visual style &amp; watermark</CardTitle>
          </div>
          <CardDescription>
            Choose programmatic rendering treatment and optional brand watermark placement.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="space-y-1.5">
            <label htmlFor={visualStyleId} className="block text-sm font-medium text-foreground">
              Visual style
            </label>
            <select
              id={visualStyleId}
              value={value.visual_style}
              disabled={disabled}
              onChange={(e) =>
                onChange({ ...value, visual_style: e.target.value as VisualStyle | "" })
              }
              className="h-11 w-full cursor-pointer rounded-xl border border-border bg-background px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
            >
              <option value="">Default</option>
              {VISUAL_STYLE_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>

          <label className="flex min-h-[44px] cursor-pointer items-center gap-3 rounded-xl border border-border bg-background px-3.5 py-2.5">
            <input
              type="checkbox"
              checked={value.watermark_enabled}
              disabled={disabled}
              onChange={(e) => onChange({ ...value, watermark_enabled: e.target.checked })}
              className="h-4 w-4 accent-[var(--vf-primary)]"
            />
            <span className="text-sm font-medium text-foreground">
              Display channel watermark overlay
            </span>
          </label>

          {value.watermark_enabled && (
            <fieldset className="space-y-2" disabled={disabled}>
              <legend className="text-xs font-medium text-foreground-secondary">
                Watermark corner position
              </legend>
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                {WATERMARK_POSITION_OPTIONS.map((opt) => {
                  const selected = value.watermark_position === opt.value;
                  return (
                    <button
                      key={opt.value}
                      type="button"
                      aria-pressed={selected}
                      onClick={() => onChange({ ...value, watermark_position: opt.value })}
                      className={cn(
                        "min-h-[44px] cursor-pointer rounded-xl border px-3 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]",
                        selected
                          ? "border-accent/50 bg-accent-surface text-accent"
                          : "border-border bg-background text-foreground-secondary hover:bg-surface-secondary",
                      )}
                    >
                      {opt.label}
                    </button>
                  );
                })}
              </div>
            </fieldset>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
