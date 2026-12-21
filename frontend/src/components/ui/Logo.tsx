import { cn } from "@/lib/cn";

export type LogoVariant = "mark" | "wordmark";
export type LogoSize = "sm" | "md" | "lg";

export interface LogoProps {
  readonly variant?: LogoVariant;
  readonly size?: LogoSize;
  readonly className?: string;
  readonly label?: string;
}

const MARK_SIZE_CLASSES: Record<LogoSize, string> = {
  sm: "h-6 w-6",
  md: "h-8 w-8",
  lg: "h-10 w-10",
};

const WORDMARK_SIZE_CLASSES: Record<LogoSize, string> = {
  sm: "text-base",
  md: "text-lg",
  lg: "text-2xl",
};

export function Logo({
  variant = "wordmark",
  size = "md",
  className,
  label = "ViralFlow",
}: LogoProps) {
  const isMarkOnly = variant === "mark";

  return (
    <span
      className={cn("inline-flex shrink-0 items-center gap-2.5 select-none", className)}
      role={isMarkOnly ? "img" : undefined}
      aria-label={isMarkOnly ? label : undefined}
    >
      <svg
        viewBox="0 0 40 40"
        fill="none"
        aria-hidden="true"
        className={cn("shrink-0", MARK_SIZE_CLASSES[size])}
      >
        <path fill="#b493ff" d="M1 5h10l10 20-5 10z" />
        <path fill="#8552ff" d="M16 35 30 5h9L25 35z" />
        <path fill="#b899ff" d="m16 5 10 5-6 5z" />
      </svg>
      {!isMarkOnly && (
        <span
          className={cn(
            "font-display font-semibold tracking-tight text-foreground",
            WORDMARK_SIZE_CLASSES[size],
          )}
        >
          {label}
        </span>
      )}
    </span>
  );
}
