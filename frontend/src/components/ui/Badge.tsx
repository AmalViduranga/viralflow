import type { HTMLAttributes } from "react";

import { cn } from "@/lib/cn";

export type BadgeVariant =
  "default" | "accent" | "success" | "warning" | "error" | "info" | "outline";

export interface BadgeProps extends HTMLAttributes<HTMLSpanElement> {
  readonly variant?: BadgeVariant;
}

const VARIANT_CLASSES: Record<BadgeVariant, string> = {
  default: "border-border bg-surface-secondary text-foreground-secondary",
  accent: "border-accent/30 bg-accent-surface text-accent",
  success:
    "border-[var(--vf-success-border)] bg-[var(--vf-success-bg)] text-[var(--vf-success-fg)]",
  warning:
    "border-[var(--vf-warning-border)] bg-[var(--vf-warning-bg)] text-[var(--vf-warning-fg)]",
  error: "border-[var(--vf-error-border)] bg-[var(--vf-error-bg)] text-[var(--vf-error-fg)]",
  info: "border-[var(--vf-info-border)] bg-[var(--vf-info-bg)] text-[var(--vf-info-fg)]",
  outline: "border-border bg-transparent text-foreground",
};

export function Badge({ className, variant = "default", ...props }: BadgeProps) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-xs font-medium",
        VARIANT_CLASSES[variant],
        className,
      )}
      {...props}
    />
  );
}
