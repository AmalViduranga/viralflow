import {
  CalendarClock,
  ChevronDown,
  ChevronUp,
  Clock,
  Copy,
  CopyCheck,
  Plus,
  Trash2,
} from "lucide-react";
import { useState } from "react";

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
import { formatUtcInstant, WEEKDAY_SHORT_LABELS } from "@/features/channels/channelFormatters";
import {
  type FieldErrorMap,
  type ScheduleFormState,
  type ScheduleSlotDraft,
} from "@/features/channels/wizard/wizardConfig";
import { cn } from "@/lib/cn";
import type { ChannelScheduleResponse, DstAdjustment } from "@/types/channels";

const WEEKDAY_FULL_LABELS = [
  "Monday",
  "Tuesday",
  "Wednesday",
  "Thursday",
  "Friday",
  "Saturday",
  "Sunday",
] as const;

const MAX_SLOTS_PER_DAY = 10;
const MAX_TOTAL_SLOTS = 70;

export interface ScheduleStepFormProps {
  readonly value: ScheduleFormState;
  readonly timezone: string;
  readonly serverSchedule: ChannelScheduleResponse | null;
  readonly isDirty: boolean;
  readonly errors: FieldErrorMap;
  readonly disabled: boolean;
  readonly onChange: (next: ScheduleFormState) => void;
}

function makeLocalSlotId(day: number, time: string): string {
  return `slot-${day}-${time}-${Math.random().toString(36).slice(2, 8)}`;
}

function sortSlots(slots: ScheduleSlotDraft[]): ScheduleSlotDraft[] {
  return [...slots].sort((a, b) =>
    a.day_of_week !== b.day_of_week
      ? a.day_of_week - b.day_of_week
      : a.slot_time_local.localeCompare(b.slot_time_local),
  );
}

function formatDstBadge(adj: DstAdjustment): { label: string; variant: "warning" | "info" } | null {
  if (adj === "spring_forward_shifted") {
    return { label: "DST spring-forward shifted", variant: "warning" };
  }
  if (adj === "fall_back_first_occurrence") {
    return { label: "DST fall-back (1st occurrence)", variant: "info" };
  }
  return null;
}

export function ScheduleStepForm({
  value,
  timezone,
  serverSchedule,
  isDirty,
  errors,
  disabled,
  onChange,
}: ScheduleStepFormProps) {
  const [newTimeByDay, setNewTimeByDay] = useState<Record<number, string>>({
    0: "12:00",
    1: "12:00",
    2: "12:00",
    3: "12:00",
    4: "12:00",
    5: "12:00",
    6: "12:00",
  });
  const [dayError, setDayError] = useState<string | null>(null);
  const [expandedDay, setExpandedDay] = useState<number>(0);
  const [copySourceDay, setCopySourceDay] = useState<number | null>(null);
  const [copyTargets, setCopyTargets] = useState<number[]>([]);
  const [clearDialogOpen, setClearDialogOpen] = useState(false);

  const totalSlots = value.slots.length;
  const enabledSlots = value.slots.filter((s) => s.enabled).length;

  function slotsForDay(day: number): ScheduleSlotDraft[] {
    return value.slots
      .filter((s) => s.day_of_week === day)
      .sort((a, b) => a.slot_time_local.localeCompare(b.slot_time_local));
  }

  function handleAddSlot(day: number) {
    setDayError(null);
    const timeStr = (newTimeByDay[day] ?? "12:00").trim();
    if (!/^([01]\d|2[0-3]):([0-5]\d)$/.test(timeStr)) {
      setDayError("Enter a valid 24-hour HH:MM publishing time.");
      return;
    }
    const existingForDay = slotsForDay(day);
    if (existingForDay.some((s) => s.slot_time_local === timeStr)) {
      setDayError(`${WEEKDAY_FULL_LABELS[day]} already has a publishing slot at ${timeStr}.`);
      return;
    }
    if (existingForDay.length >= MAX_SLOTS_PER_DAY) {
      setDayError(`At most ${MAX_SLOTS_PER_DAY} slots are allowed on ${WEEKDAY_FULL_LABELS[day]}.`);
      return;
    }
    if (totalSlots >= MAX_TOTAL_SLOTS) {
      setDayError(`Weekly schedule limit of ${MAX_TOTAL_SLOTS} slots reached.`);
      return;
    }
    onChange({
      slots: sortSlots([
        ...value.slots,
        {
          localId: makeLocalSlotId(day, timeStr),
          day_of_week: day,
          slot_time_local: timeStr,
          enabled: true,
        },
      ]),
    });
  }

  function handleUpdateSlotTime(localId: string, day: number, nextTime: string) {
    setDayError(null);
    if (!/^([01]\d|2[0-3]):([0-5]\d)$/.test(nextTime)) {
      return;
    }
    const duplicate = value.slots.some(
      (s) => s.localId !== localId && s.day_of_week === day && s.slot_time_local === nextTime,
    );
    if (duplicate) {
      setDayError(`${WEEKDAY_FULL_LABELS[day]} already has a slot at ${nextTime}.`);
      return;
    }
    onChange({
      slots: sortSlots(
        value.slots.map((s) => (s.localId === localId ? { ...s, slot_time_local: nextTime } : s)),
      ),
    });
  }

  function handleToggleSlot(localId: string) {
    setDayError(null);
    onChange({
      slots: value.slots.map((s) => (s.localId === localId ? { ...s, enabled: !s.enabled } : s)),
    });
  }

  function handleRemoveSlot(localId: string) {
    setDayError(null);
    onChange({
      slots: value.slots.filter((s) => s.localId !== localId),
    });
  }

  function applyDaySlotsToTargets(sourceDay: number, targetDays: readonly number[]) {
    setDayError(null);
    const sourceSlots = slotsForDay(sourceDay);
    const targetSet = new Set(targetDays.filter((d) => d !== sourceDay));
    if (targetSet.size === 0) return;

    const preserved = value.slots.filter((s) => !targetSet.has(s.day_of_week));
    const cloned: ScheduleSlotDraft[] = [];
    for (const targetDay of targetSet) {
      for (const slot of sourceSlots) {
        cloned.push({
          localId: makeLocalSlotId(targetDay, slot.slot_time_local),
          day_of_week: targetDay,
          slot_time_local: slot.slot_time_local,
          enabled: slot.enabled,
        });
      }
    }
    const nextSlots = sortSlots([...preserved, ...cloned]);
    if (nextSlots.length > MAX_TOTAL_SLOTS) {
      setDayError(
        `Copying would exceed the maximum ${MAX_TOTAL_SLOTS} weekly slots. Reduce slots before copying.`,
      );
      return;
    }
    onChange({ slots: nextSlots });
    setCopySourceDay(null);
    setCopyTargets([]);
  }

  function handleApplyToAllDays(sourceDay: number) {
    applyDaySlotsToTargets(sourceDay, [0, 1, 2, 3, 4, 5, 6]);
  }

  function handleClearSchedule() {
    setClearDialogOpen(false);
    setDayError(null);
    onChange({ slots: [] });
  }

  function renderDayEditorBody(day: number) {
    const daySlots = slotsForDay(day);
    const dayName = WEEKDAY_FULL_LABELS[day]!;
    const isCopyOpen = copySourceDay === day;

    return (
      <div className="flex flex-1 flex-col justify-between gap-3">
        <div className="space-y-2">
          {daySlots.length === 0 ? (
            <p className="flex min-h-[44px] items-center rounded-lg border border-dashed border-border/80 bg-surface-secondary/20 px-3 py-2 text-xs text-foreground-muted">
              No slots scheduled
            </p>
          ) : (
            <ul className="space-y-2">
              {daySlots.map((slot) => (
                <li
                  key={slot.localId}
                  className={cn(
                    "flex items-center justify-between gap-2 rounded-xl border px-2.5 py-2",
                    slot.enabled
                      ? "border-border bg-background"
                      : "border-border/60 bg-surface-secondary/40 opacity-75",
                  )}
                >
                  <div className="flex min-w-0 items-center gap-2">
                    <input
                      type="checkbox"
                      aria-label={`Enable ${dayName} ${slot.slot_time_local} slot`}
                      checked={slot.enabled}
                      disabled={disabled}
                      onChange={() => handleToggleSlot(slot.localId)}
                      className="h-4 w-4 shrink-0 accent-primary"
                    />
                    <input
                      type="time"
                      aria-label={`${dayName} slot time ${slot.slot_time_local}`}
                      value={slot.slot_time_local}
                      disabled={disabled}
                      onChange={(e) => handleUpdateSlotTime(slot.localId, day, e.target.value)}
                      className="h-8 rounded-lg border border-border bg-card px-2 font-mono text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                    />
                  </div>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    disabled={disabled}
                    aria-label={`Remove ${dayName} ${slot.slot_time_local} slot`}
                    onClick={() => handleRemoveSlot(slot.localId)}
                    className="h-8 w-8 shrink-0 text-foreground-muted hover:text-[var(--vf-error-fg)]"
                  >
                    <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                  </Button>
                </li>
              ))}
            </ul>
          )}
        </div>

        <div className="space-y-2.5">
          {/* Add slot row */}
          <div className="flex items-center gap-2">
            <input
              type="time"
              aria-label={`New publishing time for ${dayName}`}
              value={newTimeByDay[day] ?? "12:00"}
              disabled={disabled || daySlots.length >= MAX_SLOTS_PER_DAY}
              onChange={(e) => setNewTimeByDay((prev) => ({ ...prev, [day]: e.target.value }))}
              className="h-9 min-w-0 flex-1 rounded-lg border border-border bg-background px-2.5 font-mono text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
            />
            <Button
              type="button"
              variant="secondary"
              size="sm"
              aria-label={`Add slot to ${dayName}`}
              disabled={disabled || daySlots.length >= MAX_SLOTS_PER_DAY}
              onClick={() => handleAddSlot(day)}
              className="h-9 shrink-0 px-2.5"
            >
              <Plus className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Add</span>
            </Button>
          </div>

          {/* Copy actions */}
          {daySlots.length > 0 && !disabled && (
            <div className="flex flex-wrap items-center gap-1.5 border-t border-border/60 pt-2">
              <button
                type="button"
                onClick={() => {
                  if (isCopyOpen) {
                    setCopySourceDay(null);
                    setCopyTargets([]);
                  } else {
                    setCopySourceDay(day);
                    setCopyTargets([]);
                  }
                }}
                className="inline-flex min-h-[32px] cursor-pointer items-center gap-1 rounded-lg border border-border bg-card px-2 text-[11px] font-medium text-foreground-secondary hover:bg-surface-secondary hover:text-foreground"
              >
                <Copy className="h-3 w-3" aria-hidden="true" />
                <span>Copy to days</span>
              </button>
              <button
                type="button"
                onClick={() => handleApplyToAllDays(day)}
                aria-label={`Apply ${dayName} schedule to all days`}
                className="inline-flex min-h-[32px] cursor-pointer items-center gap-1 rounded-lg border border-border bg-card px-2 text-[11px] font-medium text-foreground-secondary hover:bg-surface-secondary hover:text-foreground"
              >
                <CopyCheck className="h-3 w-3" aria-hidden="true" />
                <span>Apply to all</span>
              </button>
            </div>
          )}

          {isCopyOpen && (
            <div className="space-y-2 rounded-xl border border-accent/35 bg-accent-surface/50 p-2.5">
              <p className="text-[11px] font-medium text-foreground">
                Copy {dayName}&apos;s {daySlots.length} slot(s) to:
              </p>
              <div className="flex flex-wrap gap-1">
                {WEEKDAY_SHORT_LABELS.map((shortLabel, targetIdx) => {
                  if (targetIdx === day) return null;
                  const checked = copyTargets.includes(targetIdx);
                  return (
                    <button
                      key={shortLabel}
                      type="button"
                      aria-pressed={checked}
                      onClick={() =>
                        setCopyTargets((prev) =>
                          prev.includes(targetIdx)
                            ? prev.filter((d) => d !== targetIdx)
                            : [...prev, targetIdx],
                        )
                      }
                      className={cn(
                        "min-h-[28px] cursor-pointer rounded-md border px-2 text-[11px] font-medium",
                        checked
                          ? "border-accent bg-primary text-primary-foreground"
                          : "border-border bg-card text-foreground-secondary",
                      )}
                    >
                      {shortLabel}
                    </button>
                  );
                })}
              </div>
              <div className="flex items-center gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="primary"
                  disabled={copyTargets.length === 0}
                  onClick={() => applyDaySlotsToTargets(day, copyTargets)}
                  className="h-8 text-xs"
                >
                  Apply copy
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  onClick={() => {
                    setCopySourceDay(null);
                    setCopyTargets([]);
                  }}
                  className="h-8 text-xs"
                >
                  Cancel
                </Button>
              </div>
            </div>
          )}
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      {/* Summary & Controls Header Card */}
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="space-y-1">
              <div className="flex items-center gap-2">
                <CalendarClock className="h-4 w-4 text-accent" aria-hidden="true" />
                <CardTitle>Weekly publishing schedule</CardTitle>
              </div>
              <CardDescription>
                Configure channel-local publishing slots from Monday through Sunday. Empty schedules
                are allowed when operating manually.
              </CardDescription>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant="accent">Timezone: {timezone}</Badge>
              <Badge variant="outline">
                {enabledSlots} enabled / {totalSlots} of {MAX_TOTAL_SLOTS} slots
              </Badge>
              {totalSlots > 0 && !disabled && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => setClearDialogOpen(true)}
                  className="min-h-[36px] text-xs"
                >
                  <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Clear schedule</span>
                </Button>
              )}
            </div>
          </div>
        </CardHeader>
        <CardContent className="space-y-4">
          {(dayError || errors.slots) && (
            <Alert variant="error" title="Schedule validation">
              {dayError || errors.slots}
            </Alert>
          )}

          {/* Single-DOM responsive layout: weekly grid on desktop, expandable day cards on mobile */}
          <div className="grid grid-cols-1 gap-2.5 md:grid-cols-2 md:gap-3 lg:grid-cols-3 xl:grid-cols-4">
            {WEEKDAY_FULL_LABELS.map((dayName, dayIdx) => {
              const daySlots = slotsForDay(dayIdx);
              const isOpen = expandedDay === dayIdx;
              return (
                <section
                  key={dayName}
                  aria-label={`${dayName} schedule`}
                  className="overflow-hidden rounded-xl border border-border bg-card/70 md:flex md:flex-col md:justify-between md:rounded-2xl md:p-3.5"
                >
                  {/* Desktop header */}
                  <div className="mb-3 hidden items-center justify-between gap-2 md:flex">
                    <h3 className="font-display text-sm font-semibold text-foreground">
                      {dayName}
                    </h3>
                    <span className="font-mono text-[11px] text-foreground-muted">
                      {daySlots.length}/{MAX_SLOTS_PER_DAY}
                    </span>
                  </div>

                  {/* Mobile accordion header */}
                  <button
                    type="button"
                    aria-expanded={isOpen}
                    onClick={() => setExpandedDay(isOpen ? -1 : dayIdx)}
                    className="flex min-h-[48px] w-full cursor-pointer items-center justify-between gap-2 px-3.5 py-2.5 text-left md:hidden"
                  >
                    <div className="flex items-center gap-2">
                      <span className="font-display text-sm font-semibold text-foreground">
                        {dayName}
                      </span>
                      <Badge variant={daySlots.length > 0 ? "accent" : "outline"}>
                        {daySlots.length} {daySlots.length === 1 ? "slot" : "slots"}
                      </Badge>
                    </div>
                    {isOpen ? (
                      <ChevronUp className="h-4 w-4 text-foreground-muted" aria-hidden="true" />
                    ) : (
                      <ChevronDown className="h-4 w-4 text-foreground-muted" aria-hidden="true" />
                    )}
                  </button>

                  <div
                    className={cn(
                      "flex flex-1 flex-col border-t border-border/70 p-3.5 md:border-t-0 md:p-0",
                      isOpen ? "flex" : "hidden md:flex",
                    )}
                  >
                    {renderDayEditorBody(dayIdx)}
                  </div>
                </section>
              );
            })}
          </div>
        </CardContent>
      </Card>

      {/* Server-Computed Upcoming Schedule & DST Preview */}
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Clock className="h-4 w-4 text-accent" aria-hidden="true" />
              <CardTitle>Upcoming schedule preview (Server UTC &amp; DST)</CardTitle>
            </div>
            {isDirty && <Badge variant="warning">Save step to refresh server preview</Badge>}
          </div>
          <CardDescription>
            Deterministic upcoming UTC instants computed by the backend in{" "}
            <span className="font-mono">{serverSchedule?.timezone ?? timezone}</span> with automatic
            DST transition protection.
          </CardDescription>
        </CardHeader>
        <CardContent>
          {!serverSchedule || serverSchedule.next_scheduled_previews.length === 0 ? (
            <p className="rounded-xl border border-dashed border-border bg-surface-secondary/20 px-4 py-3 text-xs text-foreground-muted">
              {totalSlots === 0
                ? "No publishing slots are currently saved. Add slots above and save to generate deterministic UTC previews."
                : "Save your schedule changes to compute upcoming server-verified UTC and DST projections."}
            </p>
          ) : (
            <ul className="divide-y divide-border/70 rounded-xl border border-border bg-background">
              {serverSchedule.next_scheduled_previews.map((preview) => {
                const dstBadge = formatDstBadge(preview.dst_adjustment);
                return (
                  <li
                    key={`${preview.scheduled_utc}-${preview.day_of_week}-${preview.slot_time_local}`}
                    className="flex flex-col gap-1.5 px-3.5 py-2.5 sm:flex-row sm:items-center sm:justify-between"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge variant="outline">
                        {WEEKDAY_SHORT_LABELS[preview.day_of_week] ?? `Day ${preview.day_of_week}`}
                      </Badge>
                      <span className="font-mono text-xs font-semibold text-foreground">
                        {preview.slot_time_local}
                      </span>
                      <span className="text-[11px] text-foreground-muted">
                        channel local ({preview.local_resolved_iso})
                      </span>
                      {dstBadge && <Badge variant={dstBadge.variant}>{dstBadge.label}</Badge>}
                    </div>
                    <span className="font-mono text-xs text-foreground-secondary">
                      {formatUtcInstant(preview.scheduled_utc)}
                    </span>
                  </li>
                );
              })}
            </ul>
          )}
        </CardContent>
      </Card>

      <ConfirmDialog
        open={clearDialogOpen}
        title="Clear weekly publishing schedule?"
        description={`Remove all ${totalSlots} configured time slots from this channel's draft schedule? You can add slots again anytime before or after saving.`}
        confirmLabel="Clear all slots"
        variant="warning"
        onCancel={() => setClearDialogOpen(false)}
        onConfirm={handleClearSchedule}
      />
    </div>
  );
}
