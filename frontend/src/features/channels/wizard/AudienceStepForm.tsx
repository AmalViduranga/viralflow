import { Clock, Globe2, Search, X } from "lucide-react";
import { useId, useMemo, useState } from "react";

import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui";
import {
  AUDIENCE_AGE_GROUP_OPTIONS,
  formatLiveTimezoneClock,
  getAvailableTimezones,
  LANGUAGE_OPTIONS,
  REGION_OPTIONS,
} from "@/features/channels/wizard/channelCatalogs";
import type { AudienceFormState, FieldErrorMap } from "@/features/channels/wizard/wizardConfig";
import { cn } from "@/lib/cn";

export interface AudienceStepFormProps {
  readonly value: AudienceFormState;
  readonly errors: FieldErrorMap;
  readonly disabled: boolean;
  readonly onChange: (next: AudienceFormState) => void;
}

export function AudienceStepForm({ value, errors, disabled, onChange }: AudienceStepFormProps) {
  const [langSearch, setLangSearch] = useState("");
  const [regionSearch, setRegionSearch] = useState("");
  const [tzSearch, setTzSearch] = useState("");

  const langSearchId = useId();
  const langSelectId = useId();
  const regionSearchId = useId();
  const tzSearchId = useId();
  const tzSelectId = useId();

  const allTimezones = useMemo(() => getAvailableTimezones(), []);

  const filteredLanguages = useMemo(() => {
    const q = langSearch.trim().toLowerCase();
    const base = q
      ? LANGUAGE_OPTIONS.filter(
          (item) => item.label.toLowerCase().includes(q) || item.value.toLowerCase().includes(q),
        )
      : LANGUAGE_OPTIONS;
    if (value.language && !base.some((item) => item.value === value.language)) {
      return [{ value: value.language, label: value.language }, ...base];
    }
    return base;
  }, [langSearch, value.language]);

  const filteredRegions = useMemo(() => {
    const q = regionSearch.trim().toLowerCase();
    if (!q) return REGION_OPTIONS;
    return REGION_OPTIONS.filter(
      (item) => item.label.toLowerCase().includes(q) || item.value.toLowerCase().includes(q),
    );
  }, [regionSearch]);

  const filteredTimezones = useMemo(() => {
    const q = tzSearch.trim().toLowerCase();
    const matched = q
      ? allTimezones.filter((tz) => tz.toLowerCase().includes(q)).slice(0, 60)
      : allTimezones.slice(0, 60);
    if (value.timezone && !matched.includes(value.timezone)) {
      return [value.timezone, ...matched];
    }
    return matched;
  }, [allTimezones, tzSearch, value.timezone]);

  const liveClock = useMemo(() => formatLiveTimezoneClock(value.timezone), [value.timezone]);

  function toggleRegion(code: string) {
    if (value.target_regions.includes(code)) {
      onChange({
        ...value,
        target_regions: value.target_regions.filter((r) => r !== code),
      });
    } else if (value.target_regions.length < 20) {
      onChange({
        ...value,
        target_regions: [...value.target_regions, code],
      });
    }
  }

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader>
          <div className="flex items-center gap-2">
            <Globe2 className="h-4 w-4 text-accent" aria-hidden="true" />
            <CardTitle>Language &amp; target markets</CardTitle>
          </div>
          <CardDescription>
            Configure the primary narration language and target countries independently for this
            channel.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-5">
          {/* Searchable language selector */}
          <div className="space-y-2">
            <label htmlFor={langSelectId} className="block text-sm font-medium text-foreground">
              Primary language <span className="text-[var(--vf-error-fg)]">*</span>
            </label>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <div className="relative">
                <label htmlFor={langSearchId} className="sr-only">
                  Filter languages
                </label>
                <Search
                  className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-foreground-muted"
                  aria-hidden="true"
                />
                <input
                  id={langSearchId}
                  type="search"
                  value={langSearch}
                  disabled={disabled}
                  onChange={(e) => setLangSearch(e.target.value)}
                  placeholder="Filter languages (e.g. English, Sinhala)..."
                  className="flex h-11 w-full rounded-xl border border-border bg-background pl-9 pr-3 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                />
              </div>
              <select
                id={langSelectId}
                value={value.language}
                disabled={disabled}
                onChange={(e) => onChange({ ...value, language: e.target.value })}
                aria-invalid={Boolean(errors.language)}
                className="h-11 w-full cursor-pointer rounded-xl border border-border bg-background px-3 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              >
                {filteredLanguages.map((lang) => (
                  <option key={lang.value} value={lang.value}>
                    {lang.label} ({lang.value})
                  </option>
                ))}
              </select>
            </div>
            {errors.language && (
              <p className="text-xs text-[var(--vf-error-fg)]">{errors.language}</p>
            )}
          </div>

          {/* Multi-select target countries/regions */}
          <div className="space-y-2.5">
            <div className="flex items-center justify-between gap-2">
              <label htmlFor={regionSearchId} className="text-sm font-medium text-foreground">
                Target countries / regions <span className="text-[var(--vf-error-fg)]">*</span>
              </label>
              <span className="text-xs text-foreground-muted">
                {value.target_regions.length} / 20 selected
              </span>
            </div>

            {value.target_regions.length > 0 && (
              <div className="flex flex-wrap gap-1.5" aria-label="Selected target regions">
                {value.target_regions.map((code) => {
                  const found = REGION_OPTIONS.find((r) => r.value === code);
                  return (
                    <span
                      key={code}
                      className="inline-flex items-center gap-1 rounded-full border border-accent/35 bg-accent-surface px-2.5 py-1 text-xs font-medium text-accent"
                    >
                      <span>{found ? `${found.label} (${code})` : code}</span>
                      <button
                        type="button"
                        disabled={disabled}
                        aria-label={`Remove region ${code}`}
                        onClick={() => toggleRegion(code)}
                        className="ml-0.5 inline-flex h-4 w-4 cursor-pointer items-center justify-center rounded-full hover:bg-primary/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                      >
                        <X className="h-3 w-3" aria-hidden="true" />
                      </button>
                    </span>
                  );
                })}
              </div>
            )}

            <div className="relative">
              <Search
                className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-foreground-muted"
                aria-hidden="true"
              />
              <input
                id={regionSearchId}
                type="search"
                value={regionSearch}
                disabled={disabled}
                onChange={(e) => setRegionSearch(e.target.value)}
                placeholder="Search countries or ISO codes (e.g. US, Sri Lanka, GB)..."
                className="flex h-11 w-full rounded-xl border border-border bg-background pl-9 pr-3 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              />
            </div>

            <div className="flex max-h-40 flex-wrap gap-1.5 overflow-y-auto rounded-xl border border-border bg-surface-secondary/30 p-3">
              {filteredRegions.map((region) => {
                const selected = value.target_regions.includes(region.value);
                return (
                  <button
                    key={region.value}
                    type="button"
                    disabled={disabled || (!selected && value.target_regions.length >= 20)}
                    aria-pressed={selected}
                    onClick={() => toggleRegion(region.value)}
                    className={cn(
                      "inline-flex min-h-[36px] cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-50",
                      selected
                        ? "border-accent/40 bg-accent-surface text-accent"
                        : "border-border bg-card text-foreground-secondary hover:bg-surface-secondary hover:text-foreground",
                    )}
                  >
                    <span>{region.label}</span>
                    <span className="font-mono text-[10px] opacity-75">{region.value}</span>
                  </button>
                );
              })}
            </div>
            {errors.target_regions && (
              <p className="text-xs text-[var(--vf-error-fg)]">{errors.target_regions}</p>
            )}
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <div className="flex items-center gap-2">
            <Clock className="h-4 w-4 text-accent" aria-hidden="true" />
            <CardTitle>Timezone &amp; viewer profile</CardTitle>
          </div>
          <CardDescription>
            Publishing slots and daily generation limits evaluate using the channel&apos;s IANA
            timezone with automatic DST handling.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-5">
          {/* Searchable IANA timezone */}
          <div className="space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <label htmlFor={tzSelectId} className="text-sm font-medium text-foreground">
                IANA timezone <span className="text-[var(--vf-error-fg)]">*</span>
              </label>
              {liveClock && (
                <span className="text-xs text-foreground-muted">Local time: {liveClock}</span>
              )}
            </div>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <div className="relative">
                <label htmlFor={tzSearchId} className="sr-only">
                  Search IANA timezones
                </label>
                <Search
                  className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-foreground-muted"
                  aria-hidden="true"
                />
                <input
                  id={tzSearchId}
                  type="search"
                  value={tzSearch}
                  disabled={disabled}
                  onChange={(e) => setTzSearch(e.target.value)}
                  placeholder="Search timezone (e.g. America/New_York, Colombo)..."
                  className="flex h-11 w-full rounded-xl border border-border bg-background pl-9 pr-3 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                />
              </div>
              <select
                id={tzSelectId}
                value={value.timezone}
                disabled={disabled}
                onChange={(e) => onChange({ ...value, timezone: e.target.value })}
                aria-invalid={Boolean(errors.timezone)}
                className="h-11 w-full cursor-pointer rounded-xl border border-border bg-background px-3 font-mono text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              >
                {filteredTimezones.map((tz) => (
                  <option key={tz} value={tz}>
                    {tz}
                  </option>
                ))}
              </select>
            </div>
            {errors.timezone && (
              <p className="text-xs text-[var(--vf-error-fg)]">{errors.timezone}</p>
            )}
          </div>

          {/* Audience age group */}
          <fieldset className="space-y-2.5" disabled={disabled}>
            <legend className="text-sm font-medium text-foreground">Audience age group</legend>
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
              {AUDIENCE_AGE_GROUP_OPTIONS.map((option) => {
                const selected = value.audience_age_group === option.value;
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
                        name="audience_age_group"
                        value={option.value}
                        checked={selected}
                        onChange={() => onChange({ ...value, audience_age_group: option.value })}
                        className="h-4 w-4 accent-[var(--vf-primary)]"
                      />
                      <span className="text-sm font-medium text-foreground">{option.label}</span>
                    </div>
                    {option.description && (
                      <p className="pl-6 text-xs leading-relaxed text-foreground-secondary">
                        {option.description}
                      </p>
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
