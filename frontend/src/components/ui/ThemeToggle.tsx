import { Moon, Sun } from "lucide-react";

import { Button } from "@/components/ui/Button";
import { useTheme } from "@/hooks/useTheme";
import { cn } from "@/lib/cn";

export interface ThemeToggleProps {
  readonly className?: string;
  readonly showLabel?: boolean;
}

export function ThemeToggle({ className, showLabel = false }: ThemeToggleProps) {
  const { theme, toggleTheme } = useTheme();
  const isDark = theme === "dark";
  const actionLabel = isDark ? "Switch to light theme" : "Switch to dark theme";

  return (
    <Button
      variant="secondary"
      size={showLabel ? "sm" : "icon"}
      onClick={toggleTheme}
      aria-label={actionLabel}
      aria-pressed={!isDark}
      title={actionLabel}
      className={cn(showLabel && "px-3", className)}
    >
      {isDark ? (
        <Sun className="h-4 w-4 shrink-0" aria-hidden="true" />
      ) : (
        <Moon className="h-4 w-4 shrink-0" aria-hidden="true" />
      )}
      {showLabel && <span>{isDark ? "Light" : "Dark"}</span>}
    </Button>
  );
}
