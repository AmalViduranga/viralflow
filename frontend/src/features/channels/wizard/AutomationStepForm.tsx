import { AlertTriangle, Bot, CheckCircle2, Info, ShieldAlert, Sliders } from "lucide-react";
import { useId } from "react";

import {
  Alert,
  Badge,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui";
import {
  type AutomationFormState,
  type FieldErrorMap,
  validateAutomationStep,
} from "@/features/channels/wizard/wizardConfig";
import { cn } from "@/lib/cn";
import type { AutomationMode } from "@/types/channels";

export interface AutomationStepFormProps {
  readonly value: AutomationFormState;
  readonly errors: FieldErrorMap;
  readonly disabled: boolean;
  readonly onChange: (next: AutomationFormState) => void;
}

interface ModeOption {
  readonly mode: AutomationMode;
  readonly title: string;
  readonly subtitle: string;
  readonly badge: string;
}

const MODE_OPTIONS: readonly ModeOption[] = [
  {
    mode: "manual",
    title: "Manual",
    subtitle:
      "You trigger every draft and publication manually. Automatic generation and publishing remain disabled.",
    badge: "Safest default",
  },
  {
    mode: "semi_auto",
    title: "Semi-Automatic",
    subtitle:
      "Automatically generates video drafts up to your daily limit, while requiring manual approval before publishing.",
    badge: "Review gated",
  },
  {
    mode: "full_auto",
    title: "Fully Automatic",
    subtitle:
      "Supports autonomous generation and publishing once you explicitly opt in, connect OAuth platforms, and deploy workers.",
    badge: "Explicit opt-in",
  },
];

export function AutomationStepForm({ value, errors, disabled, onChange }: AutomationStepFormProps) {
  const targetId = useId();
  const limitId = useId();

  const liveErrors = validateAutomationStep(value);
  const combinationError = errors.automation_combination ?? liveErrors.automation_combination;
  const targetError = errors.daily_target ?? liveErrors.daily_target;
  const limitError = errors.daily_generation_limit ?? liveErrors.daily_generation_limit;

  /**
   * Apply safe, explicit mode presets.
   * Never automatically enable `auto_publish` when switching modes.
   */
  function handleModeSelect(mode: AutomationMode) {
    if (mode === "manual") {
      onChange({
        ...value,
        automation_mode: "manual",
        auto_generate: false,
        auto_publish: false,
        require_manual_review: true,
      });
      return;
    }
    if (mode === "semi_auto") {
      onChange({
        ...value,
        automation_mode: "semi_auto",
        auto_generate: true,
        auto_publish: false,
        require_manual_review: true,
      });
      return;
    }
    // Fully Automatic: enable auto_generate, keep auto_publish FALSE until admin explicitly opts in.
    onChange({
      ...value,
      automation_mode: "full_auto",
      auto_generate: true,
      auto_publish: false,
      require_manual_review: true,
    });
  }

  return (
    <div className="space-y-6">
      {/* Operating Mode Cards */}
      <Card>
        <CardHeader>
          <div className="flex items-center gap-2">
            <Bot className="h-4 w-4 text-accent" aria-hidden="true" />
            <CardTitle>Operating mode</CardTitle>
          </div>
          <CardDescription>
            Choose how ViralFlow should handle video generation and publishing approvals for this
            channel.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <fieldset disabled={disabled} className="space-y-3">
            <legend className="sr-only">Automation operating mode</legend>
            <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
              {MODE_OPTIONS.map((opt) => {
                const selected = value.automation_mode === opt.mode;
                return (
                  <label
                    key={opt.mode}
                    className={cn(
                      "flex cursor-pointer flex-col justify-between gap-3 rounded-2xl border p-4 transition-colors",
                      selected
                        ? "border-accent/55 bg-accent-surface"
                        : "border-border bg-background hover:bg-surface-secondary/60",
                      disabled && "cursor-not-allowed opacity-60",
                    )}
                  >
                    <div className="space-y-2">
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <input
                            type="radio"
                            name="automation_mode"
                            value={opt.mode}
                            checked={selected}
                            onChange={() => handleModeSelect(opt.mode)}
                            className="h-4 w-4 accent-[var(--vf-primary)]"
                          />
                          <span className="font-display text-sm font-semibold text-foreground">
                            {opt.title}
                          </span>
                        </div>
                        <Badge variant={selected ? "accent" : "outline"}>{opt.badge}</Badge>
                      </div>
                      <p className="text-xs leading-relaxed text-foreground-secondary">
                        {opt.subtitle}
                      </p>
                    </div>
                  </label>
                );
              })}
            </div>
          </fieldset>

          {/* Safety Controls */}
          <div className="space-y-3 border-t border-border/80 pt-4">
            <p className="text-xs font-semibold uppercase tracking-wide text-foreground-muted">
              Generation &amp; publishing guardrails
            </p>
            <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
              <label className="flex min-h-[44px] cursor-pointer items-start gap-3 rounded-xl border border-border bg-background p-3.5">
                <input
                  type="checkbox"
                  checked={value.auto_generate}
                  disabled={disabled}
                  onChange={(e) => onChange({ ...value, auto_generate: e.target.checked })}
                  className="mt-0.5 h-4 w-4 accent-[var(--vf-primary)]"
                />
                <div>
                  <span className="block text-sm font-medium text-foreground">
                    Automatic video generation
                  </span>
                  <span className="block text-xs text-foreground-secondary">
                    Allow scheduled workers to create draft scripts and shorts.
                  </span>
                </div>
              </label>

              <label className="flex min-h-[44px] cursor-pointer items-start gap-3 rounded-xl border border-border bg-background p-3.5">
                <input
                  type="checkbox"
                  checked={value.require_manual_review}
                  disabled={disabled}
                  onChange={(e) => onChange({ ...value, require_manual_review: e.target.checked })}
                  className="mt-0.5 h-4 w-4 accent-[var(--vf-primary)]"
                />
                <div>
                  <span className="block text-sm font-medium text-foreground">
                    Require manual approval
                  </span>
                  <span className="block text-xs text-foreground-secondary">
                    Hold generated videos until an administrator approves publishing.
                  </span>
                </div>
              </label>

              <label className="flex min-h-[44px] cursor-pointer items-start gap-3 rounded-xl border border-border bg-background p-3.5">
                <input
                  type="checkbox"
                  checked={value.auto_publish}
                  disabled={disabled}
                  onChange={(e) => onChange({ ...value, auto_publish: e.target.checked })}
                  className="mt-0.5 h-4 w-4 accent-[var(--vf-primary)]"
                />
                <div>
                  <span className="block text-sm font-medium text-foreground">
                    Automatic publishing
                  </span>
                  <span className="block text-xs text-foreground-secondary">
                    Requires Fully Automatic mode, auto-generation on, and manual approval off.
                  </span>
                </div>
              </label>
            </div>

            {combinationError && (
              <Alert variant="error" title="Incompatible automation combination">
                {combinationError}
              </Alert>
            )}

            {value.automation_mode === "full_auto" && !value.auto_publish && !combinationError && (
              <Alert variant="info" title="Automatic publishing remains off">
                Fully Automatic mode is selected, but automatic publishing stays disabled until you
                explicitly uncheck <strong>Require manual approval</strong> and enable{" "}
                <strong>Automatic publishing</strong>.
              </Alert>
            )}

            {value.auto_publish && !combinationError && (
              <Alert variant="warning" title="Explicit automatic publishing configured">
                <div className="flex items-start gap-2">
                  <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                  <span>
                    This channel is configured to publish automatically once workers and verified
                    OAuth destinations are active. You can pause or archive this channel at any time
                    to halt publishing.
                  </span>
                </div>
              </Alert>
            )}
          </div>
        </CardContent>
      </Card>

      {/* Daily Generation Quotas & Optimization */}
      <Card>
        <CardHeader>
          <div className="flex items-center gap-2">
            <Sliders className="h-4 w-4 text-accent" aria-hidden="true" />
            <CardTitle>Daily quotas &amp; optimization</CardTitle>
          </div>
          <CardDescription>
            Evaluated per channel local day in the channel&apos;s configured IANA timezone to bound
            compute and free-tier quota usage.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-5">
          <div className="grid grid-cols-1 gap-5 sm:grid-cols-2">
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <label htmlFor={targetId} className="text-sm font-medium text-foreground">
                  Daily video target
                </label>
                <span className="font-mono text-sm font-semibold text-accent">
                  {value.daily_target} / day
                </span>
              </div>
              <input
                id={targetId}
                type="range"
                min={1}
                max={10}
                step={1}
                disabled={disabled}
                value={value.daily_target}
                onChange={(e) => {
                  const nextTarget = Number(e.target.value);
                  onChange({
                    ...value,
                    daily_target: nextTarget,
                    daily_generation_limit: Math.max(value.daily_generation_limit, nextTarget),
                  });
                }}
                className="w-full accent-[var(--vf-primary)]"
              />
              <p className="text-xs text-foreground-muted">
                Target number of finished short-form videos to produce each day (1–10, default 2).
              </p>
              {targetError && <p className="text-xs text-[var(--vf-error-fg)]">{targetError}</p>}
            </div>

            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <label htmlFor={limitId} className="text-sm font-medium text-foreground">
                  Daily generation limit
                </label>
                <span className="font-mono text-sm font-semibold text-accent">
                  {value.daily_generation_limit} / day
                </span>
              </div>
              <input
                id={limitId}
                type="range"
                min={1}
                max={15}
                step={1}
                disabled={disabled}
                value={value.daily_generation_limit}
                onChange={(e) =>
                  onChange({ ...value, daily_generation_limit: Number(e.target.value) })
                }
                className="w-full accent-[var(--vf-primary)]"
              />
              <p className="text-xs text-foreground-muted">
                Hard daily cap including retries or regenerated drafts (must be &ge; daily target,
                max 15).
              </p>
              {limitError && <p className="text-xs text-[var(--vf-error-fg)]">{limitError}</p>}
            </div>
          </div>

          <div className="rounded-xl border border-border bg-surface-secondary/40 p-3.5 text-xs leading-relaxed text-foreground-secondary">
            <div className="flex items-start gap-2">
              <Info className="mt-0.5 h-4 w-4 shrink-0 text-accent" aria-hidden="true" />
              <p>
                <strong>Daily generation targets vs. per-platform publishing limits:</strong> Daily
                video target and generation limit control how many original shorts this channel can
                generate per local day. Per-platform publishing limits (configured separately for
                YouTube Shorts and Facebook Reels in Step 7) cap how many uploads each destination
                accepts per day.
              </p>
            </div>
          </div>

          <label className="flex min-h-[44px] cursor-pointer items-start gap-3 rounded-xl border border-border bg-background p-3.5">
            <input
              type="checkbox"
              checked={value.schedule_optimization_enabled}
              disabled={disabled}
              onChange={(e) =>
                onChange({ ...value, schedule_optimization_enabled: e.target.checked })
              }
              className="mt-0.5 h-4 w-4 accent-[var(--vf-primary)]"
            />
            <div>
              <span className="block text-sm font-medium text-foreground">
                Allow future analytics-based schedule optimization
              </span>
              <span className="block text-xs text-foreground-secondary">
                Opts this channel into future performance-driven time slot suggestions once
                analytics ingestion is enabled. Manual slots remain active until changed.
              </span>
            </div>
          </label>
        </CardContent>
      </Card>

      {/* Honest Runtime Boundary Notice */}
      <Alert variant="warning" title="Configuration only — workers and OAuth not yet deployed">
        <div className="flex items-start gap-2">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <div className="space-y-1 text-xs">
            <p>
              Saving automation settings stores your channel preferences cleanly in PostgreSQL, but
              AI generation workers, scheduled execution, and official YouTube/Facebook OAuth
              integrations are not yet operational.
            </p>
            <p className="flex items-center gap-1.5 text-foreground-secondary">
              <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-accent" aria-hidden="true" />
              No videos will be generated or published automatically during Milestone 04.
            </p>
          </div>
        </div>
      </Alert>
    </div>
  );
}
