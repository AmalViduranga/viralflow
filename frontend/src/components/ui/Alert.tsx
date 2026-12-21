import { AlertCircle, AlertTriangle, CheckCircle2, Info } from "lucide-react";
import type { HTMLAttributes, ReactNode } from "react";

import { cn } from "@/lib/cn";

export type AlertVariant = "info" | "success" | "warning" | "error";

export interface AlertProps extends HTMLAttributes<HTMLDivElement> {
  readonly variant?: AlertVariant;
  readonly title?: string;
  readonly children: ReactNode;
}

const VARIANT_STYLES: Record<AlertVariant, string> = {
  info: "border-[var(--vf-info-border)] bg-[var(--vf-info-bg)] text-[var(--vf-info-fg)]",
  success:
    "border-[var(--vf-success-border)] bg-[var(--vf-success-bg)] text-[var(--vf-success-fg)]",
  warning:
    "border-[var(--vf-warning-border)] bg-[var(--vf-warning-bg)] text-[var(--vf-warning-fg)]",
  error: "border-[var(--vf-error-border)] bg-[var(--vf-error-bg)] text-[var(--vf-error-fg)]",
};

const VARIANT_ICONS = {
  info: Info,
  success: CheckCircle2,
  warning: AlertTriangle,
  error: AlertCircle,
} as const;

export function Alert({ className, variant = "info", title, children, ...props }: AlertProps) {
  const Icon = VARIANT_ICONS[variant];
  const semanticRole = variant === "error" || variant === "warning" ? "alert" : "status";

  return (
    <div
      role={semanticRole}
      className={cn(
        "flex items-start gap-3 rounded-xl border px-4 py-3 text-sm",
        VARIANT_STYLES[variant],
        className,
      )}
      {...props}
    >
      <Icon className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
      <div className="min-w-0 flex-1 space-y-0.5">
        {title && <p className="font-medium leading-5">{title}</p>}
        <div className="text-xs leading-relaxed text-foreground-secondary">{children}</div>
      </div>
    </div>
  );
}
