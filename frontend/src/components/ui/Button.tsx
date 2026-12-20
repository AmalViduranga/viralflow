import { type ButtonHTMLAttributes, forwardRef } from "react";

import { cn } from "@/lib/cn";

export type ButtonVariant = "primary" | "secondary" | "outline" | "ghost" | "destructive";
export type ButtonSize = "sm" | "md" | "lg" | "icon";

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  readonly variant?: ButtonVariant;
  readonly size?: ButtonSize;
}

const VARIANT_CLASSES: Record<ButtonVariant, string> = {
  primary:
    "bg-primary text-primary-foreground shadow-[var(--vf-shadow-sm)] hover:bg-primary-hover active:translate-y-px",
  secondary:
    "bg-surface-secondary text-foreground border border-border hover:bg-accent-surface hover:text-accent",
  outline:
    "border border-border bg-transparent text-foreground hover:bg-surface-secondary hover:border-accent/50",
  ghost:
    "bg-transparent text-foreground-secondary hover:bg-surface-secondary hover:text-foreground",
  destructive:
    "bg-[var(--vf-error-bg)] text-[var(--vf-error-fg)] border border-[var(--vf-error-border)] hover:brightness-110",
};

const SIZE_CLASSES: Record<ButtonSize, string> = {
  sm: "h-8 rounded-lg px-3 text-xs font-medium",
  md: "h-10 rounded-lg px-4 text-sm font-medium",
  lg: "h-11 rounded-xl px-5 text-sm font-semibold",
  icon: "h-10 w-10 rounded-lg p-0",
};

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { className, variant = "primary", size = "md", type = "button", ...props },
  ref,
) {
  return (
    <button
      ref={ref}
      type={type}
      className={cn(
        "inline-flex cursor-pointer items-center justify-center gap-2 whitespace-nowrap transition-colors duration-150",
        "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-background",
        "disabled:pointer-events-none disabled:opacity-50",
        VARIANT_CLASSES[variant],
        SIZE_CLASSES[size],
        className,
      )}
      {...props}
    />
  );
});
