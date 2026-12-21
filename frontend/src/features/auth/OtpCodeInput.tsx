import { type ClipboardEvent, forwardRef, useId } from "react";

import { OTP_CODE_LENGTH, sanitizeOtpDigits } from "@/features/auth/otp";
import { cn } from "@/lib/cn";

export interface OtpCodeInputProps {
  readonly id?: string;
  readonly label?: string;
  readonly value: string;
  readonly onChange: (digits: string) => void;
  readonly error?: string;
  readonly hint?: string;
  readonly disabled?: boolean;
  readonly autoFocus?: boolean;
}

/**
 * Accessible 6-digit numeric TOTP input supporting mobile numeric keypads,
 * OS one-time-code autofill, and full-code paste (including spaces or hyphens).
 */
export const OtpCodeInput = forwardRef<HTMLInputElement, OtpCodeInputProps>(function OtpCodeInput(
  {
    id,
    label = "6-digit authentication code",
    value,
    onChange,
    error,
    hint,
    disabled = false,
    autoFocus = false,
  },
  ref,
) {
  const generatedId = useId();
  const inputId = id ?? generatedId;
  const hintId = hint ? `${inputId}-hint` : undefined;
  const errorId = error ? `${inputId}-error` : undefined;
  const describedBy = [errorId, hintId].filter(Boolean).join(" ") || undefined;

  function handlePaste(event: ClipboardEvent<HTMLInputElement>) {
    const pasted = event.clipboardData?.getData("text");
    if (typeof pasted === "string" && pasted.length > 0) {
      event.preventDefault();
      onChange(sanitizeOtpDigits(pasted));
    }
  }

  return (
    <div className="flex w-full flex-col gap-1.5">
      <div className="flex items-center justify-between gap-2">
        <label htmlFor={inputId} className="text-sm font-medium text-foreground">
          {label}
        </label>
        <span className="font-mono text-xs text-foreground-muted" aria-hidden="true">
          {value.length}/{OTP_CODE_LENGTH}
        </span>
      </div>
      <input
        ref={ref}
        id={inputId}
        name="otp"
        type="text"
        inputMode="numeric"
        pattern="[0-9]*"
        autoComplete="one-time-code"
        autoCapitalize="off"
        autoCorrect="off"
        spellCheck={false}
        maxLength={OTP_CODE_LENGTH}
        value={value}
        disabled={disabled}
        autoFocus={autoFocus}
        placeholder="000000"
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy}
        onChange={(event) => onChange(sanitizeOtpDigits(event.target.value))}
        onPaste={handlePaste}
        className={cn(
          "h-12 w-full rounded-lg border bg-surface-secondary px-4 text-center font-mono text-xl font-semibold tracking-[0.45em] text-foreground",
          "placeholder:tracking-[0.45em] placeholder:text-foreground-muted/50 transition-colors duration-150",
          "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-background",
          "disabled:cursor-not-allowed disabled:opacity-50",
          error ? "border-[var(--vf-error-fg)]" : "border-border hover:border-foreground-muted/60",
        )}
      />
      {error && (
        <p id={errorId} role="alert" className="text-xs text-[var(--vf-error-fg)]">
          {error}
        </p>
      )}
      {hint && !error && (
        <p id={hintId} className="text-xs text-foreground-muted">
          {hint}
        </p>
      )}
    </div>
  );
});
