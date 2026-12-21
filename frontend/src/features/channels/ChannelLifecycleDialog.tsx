import { useId, useState } from "react";

import { ConfirmDialog } from "@/components/ui";
import { LIFECYCLE_ACTION_META } from "@/features/channels/channelFormatters";
import type { ChannelLifecycleAction } from "@/types/channels";

export interface PendingLifecycleConfirmation {
  readonly channelId: string;
  readonly channelName: string;
  readonly version: number;
  readonly action: ChannelLifecycleAction;
}

export interface ChannelLifecycleDialogProps {
  readonly pending: PendingLifecycleConfirmation | null;
  readonly isBusy: boolean;
  readonly onConfirm: (reason?: string) => void;
  readonly onCancel: () => void;
}

interface ActiveDialogProps {
  readonly pending: PendingLifecycleConfirmation;
  readonly isBusy: boolean;
  readonly onConfirm: (reason?: string) => void;
  readonly onCancel: () => void;
}

function ActiveLifecycleDialog({ pending, isBusy, onConfirm, onCancel }: ActiveDialogProps) {
  const [reason, setReason] = useState("");
  const reasonInputId = useId();
  const meta = LIFECYCLE_ACTION_META[pending.action];

  return (
    <ConfirmDialog
      open
      title={meta.confirmTitle}
      description={meta.description(pending.channelName)}
      confirmLabel={meta.confirmLabel}
      variant={meta.variant}
      isBusy={isBusy}
      onCancel={onCancel}
      onConfirm={() => onConfirm(reason.trim() || undefined)}
    >
      <div className="space-y-4">
        <ul className="space-y-1.5 rounded-xl border border-border bg-surface-secondary/70 p-3 text-xs leading-relaxed text-foreground-secondary">
          {meta.warningPoints.map((point) => (
            <li key={point} className="flex items-start gap-2">
              <span
                aria-hidden="true"
                className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-accent"
              />
              <span>{point}</span>
            </li>
          ))}
        </ul>

        <div className="space-y-1.5">
          <label
            htmlFor={reasonInputId}
            className="block text-xs font-medium text-foreground-secondary"
          >
            Operator note <span className="text-foreground-muted">(optional, max 200 chars)</span>
          </label>
          <input
            id={reasonInputId}
            type="text"
            maxLength={200}
            value={reason}
            disabled={isBusy}
            onChange={(event) => setReason(event.target.value)}
            placeholder="Reason recorded in the channel audit log"
            className="flex h-10 w-full rounded-lg border border-border bg-background px-3 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] disabled:opacity-50"
          />
        </div>
      </div>
    </ConfirmDialog>
  );
}

export function ChannelLifecycleDialog({
  pending,
  isBusy,
  onConfirm,
  onCancel,
}: ChannelLifecycleDialogProps) {
  if (!pending) {
    return null;
  }

  return (
    <ActiveLifecycleDialog
      key={`${pending.channelId}:${pending.action}:${pending.version}`}
      pending={pending}
      isBusy={isBusy}
      onConfirm={onConfirm}
      onCancel={onCancel}
    />
  );
}
