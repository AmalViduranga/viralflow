import { Plus, Shield, Sparkles, Tag, Trash2, X } from "lucide-react";
import { useId, useState } from "react";

import {
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui";
import {
  CONTENT_SAFETY_OPTIONS,
  CONTENT_STYLE_OPTIONS,
  CONTENT_TONE_OPTIONS,
  HOOK_STYLE_OPTIONS,
  normalizeNicheSlugClient,
} from "@/features/channels/wizard/channelCatalogs";
import type { ContentFormState, FieldErrorMap } from "@/features/channels/wizard/wizardConfig";
import { cn } from "@/lib/cn";
import type { ContentStyle, ContentTone, HookStyle, NicheMetadataItem } from "@/types/channels";

export interface ContentStepFormProps {
  readonly value: ContentFormState;
  readonly errors: FieldErrorMap;
  readonly nicheCatalog: readonly NicheMetadataItem[];
  readonly maxChannelNiches: number;
  readonly maxCustomNiches: number;
  readonly disabled: boolean;
  readonly onChange: (next: ContentFormState) => void;
}

function normalizeTopic(raw: string): string {
  return raw.trim().replace(/\s+/g, " ").toLowerCase();
}

export function ContentStepForm({
  value,
  errors,
  nicheCatalog,
  maxChannelNiches,
  maxCustomNiches,
  disabled,
  onChange,
}: ContentStepFormProps) {
  const [customLabel, setCustomLabel] = useState("");
  const [customDesc, setCustomDesc] = useState("");
  const [customError, setCustomError] = useState<string | null>(null);

  const [focusTopicInput, setFocusTopicInput] = useState("");
  const [excludedTopicInput, setExcludedTopicInput] = useState("");
  const [topicInputError, setTopicInputError] = useState<string | null>(null);

  const customLabelId = useId();
  const customDescId = useId();
  const focusTopicId = useId();
  const excludedTopicId = useId();
  const styleId = useId();
  const toneId = useId();
  const hookId = useId();
  const ctaId = useId();

  const predefinedSlugs = new Set(nicheCatalog.map((item) => item.slug));

  function toggleCategory(slug: string) {
    if (value.categories.includes(slug)) {
      onChange({
        ...value,
        categories: value.categories.filter((c) => c !== slug),
      });
    } else if (value.categories.length < maxChannelNiches) {
      onChange({
        ...value,
        categories: [...value.categories, slug],
      });
    }
  }

  function handleAddCustomNiche() {
    setCustomError(null);
    const label = customLabel.trim().replace(/\s+/g, " ");
    const description = customDesc.trim().replace(/\s+/g, " ");
    if (label.length < 2 || label.length > 60) {
      setCustomError("Custom niche label must be between 2 and 60 characters.");
      return;
    }
    const slug = normalizeNicheSlugClient(label);
    if (slug.length < 2 || slug.length > 48) {
      setCustomError("Custom niche label must contain at least 2 alphanumeric characters.");
      return;
    }
    if (predefinedSlugs.has(slug)) {
      setCustomError(`"${slug}" is already a predefined niche.`);
      return;
    }
    if (value.custom_niches.some((item) => item.slug === slug)) {
      setCustomError(`Custom niche "${slug}" already exists on this channel.`);
      return;
    }
    if (value.custom_niches.length >= maxCustomNiches) {
      setCustomError(`At most ${maxCustomNiches} custom niches are allowed per channel.`);
      return;
    }
    if (description.length > 200) {
      setCustomError("Custom niche description must be at most 200 characters.");
      return;
    }

    const nextCustom = [
      ...value.custom_niches,
      description ? { slug, label, description } : { slug, label },
    ];
    const nextCategories =
      value.categories.length < maxChannelNiches && !value.categories.includes(slug)
        ? [...value.categories, slug]
        : value.categories;

    onChange({
      ...value,
      custom_niches: nextCustom,
      categories: nextCategories,
    });
    setCustomLabel("");
    setCustomDesc("");
  }

  function handleRemoveCustomNiche(slug: string) {
    onChange({
      ...value,
      custom_niches: value.custom_niches.filter((item) => item.slug !== slug),
      categories: value.categories.filter((cat) => cat !== slug),
    });
  }

  function handleAddTopic(kind: "focus" | "excluded") {
    setTopicInputError(null);
    const raw = kind === "focus" ? focusTopicInput : excludedTopicInput;
    const topic = normalizeTopic(raw);
    if (topic.length < 2 || topic.length > 60) {
      setTopicInputError("Topics must be between 2 and 60 characters.");
      return;
    }
    if (kind === "focus") {
      if (value.topic_preferences.length >= 20) {
        setTopicInputError("At most 20 focus topics are allowed.");
        return;
      }
      if (value.excluded_topics.includes(topic)) {
        setTopicInputError(`"${topic}" is already in excluded topics.`);
        return;
      }
      if (!value.topic_preferences.includes(topic)) {
        onChange({ ...value, topic_preferences: [...value.topic_preferences, topic] });
      }
      setFocusTopicInput("");
    } else {
      if (value.excluded_topics.length >= 30) {
        setTopicInputError("At most 30 excluded topics are allowed.");
        return;
      }
      if (value.topic_preferences.includes(topic)) {
        setTopicInputError(`"${topic}" is already in focus topics.`);
        return;
      }
      if (!value.excluded_topics.includes(topic)) {
        onChange({ ...value, excluded_topics: [...value.excluded_topics, topic] });
      }
      setExcludedTopicInput("");
    }
  }

  return (
    <div className="space-y-6">
      {/* Predefined & custom niches */}
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Tag className="h-4 w-4 text-accent" aria-hidden="true" />
              <CardTitle>Content niches</CardTitle>
            </div>
            <Badge variant="accent">
              {value.categories.length} / {maxChannelNiches} selected
            </Badge>
          </div>
          <CardDescription>
            Combine predefined niches with channel-owned custom niches. Custom niche descriptions
            are stored strictly as untrusted editorial data.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-5">
          {/* Predefined niches */}
          <div className="space-y-2">
            <p className="text-xs font-semibold uppercase tracking-wide text-foreground-muted">
              Predefined niches
            </p>
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
              {nicheCatalog.map((item) => {
                const selected = value.categories.includes(item.slug);
                return (
                  <button
                    key={item.slug}
                    type="button"
                    disabled={
                      disabled || (!selected && value.categories.length >= maxChannelNiches)
                    }
                    aria-pressed={selected}
                    onClick={() => toggleCategory(item.slug)}
                    className={cn(
                      "flex min-h-[44px] cursor-pointer flex-col items-start gap-1 rounded-xl border p-3.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-50",
                      selected
                        ? "border-accent/50 bg-accent-surface"
                        : "border-border bg-background hover:bg-surface-secondary/60",
                    )}
                  >
                    <span className="text-sm font-semibold text-foreground">{item.label}</span>
                    {item.description && (
                      <span className="text-xs leading-relaxed text-foreground-secondary">
                        {item.description}
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
            {errors.categories && (
              <p className="text-xs text-[var(--vf-error-fg)]">{errors.categories}</p>
            )}
          </div>

          {/* Custom niches */}
          <div className="space-y-3 border-t border-border/80 pt-4">
            <div className="flex items-center justify-between gap-2">
              <p className="text-xs font-semibold uppercase tracking-wide text-foreground-muted">
                Channel custom niches
              </p>
              <span className="text-xs text-foreground-muted">
                {value.custom_niches.length} / {maxCustomNiches} custom
              </span>
            </div>

            {value.custom_niches.length > 0 && (
              <ul className="space-y-2">
                {value.custom_niches.map((custom) => {
                  const active = value.categories.includes(custom.slug);
                  return (
                    <li
                      key={custom.slug}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-border bg-surface-secondary/40 p-3"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <button
                            type="button"
                            disabled={
                              disabled || (!active && value.categories.length >= maxChannelNiches)
                            }
                            aria-pressed={active}
                            onClick={() => toggleCategory(custom.slug)}
                            className={cn(
                              "inline-flex min-h-[32px] cursor-pointer items-center rounded-lg border px-2.5 text-xs font-semibold transition-colors",
                              active
                                ? "border-accent/40 bg-accent-surface text-accent"
                                : "border-border bg-card text-foreground-secondary",
                            )}
                          >
                            {custom.label}
                          </button>
                          <span className="font-mono text-[11px] text-foreground-muted">
                            {custom.slug}
                          </span>
                        </div>
                        {custom.description && (
                          <p className="mt-1 text-xs text-foreground-secondary">
                            {custom.description}
                          </p>
                        )}
                      </div>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        disabled={disabled}
                        aria-label={`Remove custom niche ${custom.label}`}
                        onClick={() => handleRemoveCustomNiche(custom.slug)}
                        className="h-9 w-9 shrink-0 text-foreground-muted hover:text-[var(--vf-error-fg)]"
                      >
                        <Trash2 className="h-4 w-4" aria-hidden="true" />
                      </Button>
                    </li>
                  );
                })}
              </ul>
            )}

            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-12">
              <div className="sm:col-span-4">
                <label htmlFor={customLabelId} className="sr-only">
                  Custom niche label
                </label>
                <input
                  id={customLabelId}
                  type="text"
                  maxLength={60}
                  value={customLabel}
                  disabled={disabled || value.custom_niches.length >= maxCustomNiches}
                  onChange={(e) => setCustomLabel(e.target.value)}
                  placeholder="Custom niche name (e.g. Deep Sea Mysteries)"
                  className="flex h-11 w-full rounded-xl border border-border bg-background px-3 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-50"
                />
              </div>
              <div className="sm:col-span-6">
                <label htmlFor={customDescId} className="sr-only">
                  Custom niche description (optional)
                </label>
                <input
                  id={customDescId}
                  type="text"
                  maxLength={200}
                  value={customDesc}
                  disabled={disabled || value.custom_niches.length >= maxCustomNiches}
                  onChange={(e) => setCustomDesc(e.target.value)}
                  placeholder="Optional concise description (max 200 chars)"
                  className="flex h-11 w-full rounded-xl border border-border bg-background px-3 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-50"
                />
              </div>
              <div className="sm:col-span-2">
                <Button
                  type="button"
                  variant="secondary"
                  aria-label="Add custom niche"
                  disabled={
                    disabled ||
                    value.custom_niches.length >= maxCustomNiches ||
                    customLabel.trim().length < 2
                  }
                  onClick={handleAddCustomNiche}
                  className="h-11 w-full"
                >
                  <Plus className="h-4 w-4" aria-hidden="true" />
                  <span>Add</span>
                </Button>
              </div>
            </div>
            {(customError || errors.custom_niches) && (
              <p className="text-xs text-[var(--vf-error-fg)]">
                {customError || errors.custom_niches}
              </p>
            )}
          </div>
        </CardContent>
      </Card>

      {/* Topic preferences & exclusions */}
      <Card>
        <CardHeader>
          <div className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 text-accent" aria-hidden="true" />
            <CardTitle>Topics, editorial style &amp; CTA</CardTitle>
          </div>
          <CardDescription>
            Guide storytelling tone, recurring themes, excluded subjects, and closing prompts.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-5">
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            {/* Focus topics */}
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <label htmlFor={focusTopicId} className="text-sm font-medium text-foreground">
                  Topic preferences
                </label>
                <span className="text-xs text-foreground-muted">
                  {value.topic_preferences.length} / 20
                </span>
              </div>
              <div className="flex gap-2">
                <input
                  id={focusTopicId}
                  type="text"
                  maxLength={60}
                  value={focusTopicInput}
                  disabled={disabled}
                  onChange={(e) => setFocusTopicInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      handleAddTopic("focus");
                    }
                  }}
                  placeholder="e.g. everyday tech"
                  className="flex h-10 min-w-0 flex-1 rounded-xl border border-border bg-background px-3 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                />
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  aria-label="Add focus topic"
                  disabled={disabled || focusTopicInput.trim().length < 2}
                  onClick={() => handleAddTopic("focus")}
                  className="h-10 px-3"
                >
                  Add
                </Button>
              </div>
              {value.topic_preferences.length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {value.topic_preferences.map((topic) => (
                    <span
                      key={topic}
                      className="inline-flex items-center gap-1 rounded-full border border-accent/35 bg-accent-surface px-2.5 py-0.5 text-xs text-accent"
                    >
                      <span>{topic}</span>
                      <button
                        type="button"
                        disabled={disabled}
                        aria-label={`Remove focus topic ${topic}`}
                        onClick={() =>
                          onChange({
                            ...value,
                            topic_preferences: value.topic_preferences.filter((t) => t !== topic),
                          })
                        }
                        className="cursor-pointer rounded-full hover:bg-primary/20"
                      >
                        <X className="h-3 w-3" aria-hidden="true" />
                      </button>
                    </span>
                  ))}
                </div>
              )}
            </div>

            {/* Excluded topics */}
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <label htmlFor={excludedTopicId} className="text-sm font-medium text-foreground">
                  Excluded topics
                </label>
                <span className="text-xs text-foreground-muted">
                  {value.excluded_topics.length} / 30
                </span>
              </div>
              <div className="flex gap-2">
                <input
                  id={excludedTopicId}
                  type="text"
                  maxLength={60}
                  value={excludedTopicInput}
                  disabled={disabled}
                  onChange={(e) => setExcludedTopicInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      handleAddTopic("excluded");
                    }
                  }}
                  placeholder="e.g. politics"
                  className="flex h-10 min-w-0 flex-1 rounded-xl border border-border bg-background px-3 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                />
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  aria-label="Add excluded topic"
                  disabled={disabled || excludedTopicInput.trim().length < 2}
                  onClick={() => handleAddTopic("excluded")}
                  className="h-10 px-3"
                >
                  Add
                </Button>
              </div>
              {value.excluded_topics.length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {value.excluded_topics.map((topic) => (
                    <span
                      key={topic}
                      className="inline-flex items-center gap-1 rounded-full border border-[var(--vf-error-border)] bg-[var(--vf-error-bg)] px-2.5 py-0.5 text-xs text-[var(--vf-error-fg)]"
                    >
                      <span>{topic}</span>
                      <button
                        type="button"
                        disabled={disabled}
                        aria-label={`Remove excluded topic ${topic}`}
                        onClick={() =>
                          onChange({
                            ...value,
                            excluded_topics: value.excluded_topics.filter((t) => t !== topic),
                          })
                        }
                        className="cursor-pointer rounded-full hover:opacity-80"
                      >
                        <X className="h-3 w-3" aria-hidden="true" />
                      </button>
                    </span>
                  ))}
                </div>
              )}
            </div>
          </div>

          {(topicInputError || errors.topics) && (
            <p className="text-xs text-[var(--vf-error-fg)]">{topicInputError || errors.topics}</p>
          )}

          {/* Style, tone, hook */}
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <div className="space-y-1.5">
              <label htmlFor={styleId} className="block text-sm font-medium text-foreground">
                Content style
              </label>
              <select
                id={styleId}
                value={value.style}
                disabled={disabled}
                onChange={(e) => onChange({ ...value, style: e.target.value as ContentStyle | "" })}
                className="h-11 w-full cursor-pointer rounded-xl border border-border bg-background px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              >
                <option value="">Default</option>
                {CONTENT_STYLE_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>

            <div className="space-y-1.5">
              <label htmlFor={toneId} className="block text-sm font-medium text-foreground">
                Editorial tone
              </label>
              <select
                id={toneId}
                value={value.tone}
                disabled={disabled}
                onChange={(e) => onChange({ ...value, tone: e.target.value as ContentTone | "" })}
                className="h-11 w-full cursor-pointer rounded-xl border border-border bg-background px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              >
                <option value="">Default</option>
                {CONTENT_TONE_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>

            <div className="space-y-1.5">
              <label htmlFor={hookId} className="block text-sm font-medium text-foreground">
                Opening hook style
              </label>
              <select
                id={hookId}
                value={value.hook_style}
                disabled={disabled}
                onChange={(e) =>
                  onChange({ ...value, hook_style: e.target.value as HookStyle | "" })
                }
                className="h-11 w-full cursor-pointer rounded-xl border border-border bg-background px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              >
                <option value="">Default</option>
                {HOOK_STYLE_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>
          </div>

          {/* CTA template */}
          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <label htmlFor={ctaId} className="text-sm font-medium text-foreground">
                Closing call-to-action template
              </label>
              <span className="text-xs text-foreground-muted">{value.cta_template.length}/140</span>
            </div>
            <input
              id={ctaId}
              type="text"
              maxLength={140}
              value={value.cta_template}
              disabled={disabled}
              onChange={(e) => onChange({ ...value, cta_template: e.target.value })}
              placeholder="e.g. Follow for the next twist."
              className="flex h-11 w-full rounded-xl border border-border bg-background px-3.5 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
            />
            {errors.cta_template && (
              <p className="text-xs text-[var(--vf-error-fg)]">{errors.cta_template}</p>
            )}
          </div>
        </CardContent>
      </Card>

      {/* Originality, disclosure & safety */}
      <Card>
        <CardHeader>
          <div className="flex items-center gap-2">
            <Shield className="h-4 w-4 text-accent" aria-hidden="true" />
            <CardTitle>Originality &amp; content safety</CardTitle>
          </div>
          <CardDescription>
            Platform policy guardrails applied to generated scripts and metadata.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <label className="flex min-h-[44px] cursor-pointer items-start gap-3 rounded-xl border border-border bg-background p-3.5">
              <input
                type="checkbox"
                checked={value.require_originality_check}
                disabled={disabled}
                onChange={(e) =>
                  onChange({ ...value, require_originality_check: e.target.checked })
                }
                className="mt-0.5 h-4 w-4 accent-[var(--vf-primary)]"
              />
              <div>
                <span className="block text-sm font-medium text-foreground">
                  Require originality verification
                </span>
                <span className="block text-xs text-foreground-secondary">
                  Enforce original scripting checks prior to rendering.
                </span>
              </div>
            </label>

            <label className="flex min-h-[44px] cursor-pointer items-start gap-3 rounded-xl border border-border bg-background p-3.5">
              <input
                type="checkbox"
                checked={value.ai_disclosure_required}
                disabled={disabled}
                onChange={(e) => onChange({ ...value, ai_disclosure_required: e.target.checked })}
                className="mt-0.5 h-4 w-4 accent-[var(--vf-primary)]"
              />
              <div>
                <span className="block text-sm font-medium text-foreground">
                  AI-generated content disclosure
                </span>
                <span className="block text-xs text-foreground-secondary">
                  Flag published Shorts &amp; Reels for synthetic media transparency.
                </span>
              </div>
            </label>
          </div>

          <fieldset className="space-y-2" disabled={disabled}>
            <legend className="text-sm font-medium text-foreground">Content safety level</legend>
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
              {CONTENT_SAFETY_OPTIONS.map((option) => {
                const selected = value.content_safety_level === option.value;
                return (
                  <label
                    key={option.value}
                    className={cn(
                      "flex cursor-pointer flex-col gap-1 rounded-xl border p-3.5 transition-colors",
                      selected
                        ? "border-accent/50 bg-accent-surface"
                        : "border-border bg-background hover:bg-surface-secondary/60",
                    )}
                  >
                    <div className="flex items-center gap-2">
                      <input
                        type="radio"
                        name="content_safety_level"
                        value={option.value}
                        checked={selected}
                        onChange={() => onChange({ ...value, content_safety_level: option.value })}
                        className="h-4 w-4 accent-[var(--vf-primary)]"
                      />
                      <span className="text-sm font-medium text-foreground">{option.label}</span>
                    </div>
                    {option.description && (
                      <p className="pl-6 text-xs text-foreground-secondary">{option.description}</p>
                    )}
                  </label>
                );
              })}
            </div>
          </fieldset>
        </CardContent>
      </Card>
    </div>
  );
}
