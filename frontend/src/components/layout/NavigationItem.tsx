import { NavLink } from "react-router";

import type { NavItemConfig } from "@/app/routes";
import { cn } from "@/lib/cn";

export type NavigationItemVariant = "sidebar" | "sidebar-collapsed" | "mobile-tab" | "mobile-sheet";

export interface NavigationItemProps {
  readonly item: NavItemConfig;
  readonly variant?: NavigationItemVariant;
  readonly onNavigate?: () => void;
}

export function NavigationItem({ item, variant = "sidebar", onNavigate }: NavigationItemProps) {
  const Icon = item.icon;

  if (variant === "mobile-tab") {
    return (
      <NavLink
        to={item.path}
        onClick={onNavigate}
        className={({ isActive }) =>
          cn(
            "flex min-h-[44px] min-w-[44px] flex-1 flex-col items-center justify-center gap-1 rounded-lg px-1 py-1.5 text-[11px] font-medium transition-colors duration-150",
            "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-sidebar",
            isActive
              ? "text-accent font-semibold"
              : "text-foreground-secondary hover:bg-surface-secondary hover:text-foreground",
          )
        }
      >
        <Icon className="h-5 w-5 shrink-0" aria-hidden="true" />
        <span className="truncate">{item.shortLabel}</span>
      </NavLink>
    );
  }

  if (variant === "sidebar-collapsed") {
    return (
      <div className="group relative flex justify-center">
        <NavLink
          to={item.path}
          onClick={onNavigate}
          aria-label={item.label}
          title={item.label}
          className={({ isActive }) =>
            cn(
              "flex h-11 w-11 items-center justify-center rounded-xl transition-colors duration-150",
              "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-sidebar",
              isActive
                ? "bg-accent-surface text-accent"
                : "text-foreground-secondary hover:bg-surface-secondary hover:text-foreground",
            )
          }
        >
          <Icon className="h-5 w-5 shrink-0" aria-hidden="true" />
        </NavLink>
        <span
          role="tooltip"
          className={cn(
            "pointer-events-none absolute left-full top-1/2 z-40 ml-2.5 -translate-y-1/2 whitespace-nowrap rounded-lg border border-border bg-card px-2.5 py-1 text-xs font-medium text-foreground opacity-0 shadow-[var(--vf-shadow-card)] transition-opacity duration-150",
            "group-hover:opacity-100 group-focus-within:opacity-100",
          )}
        >
          {item.label}
        </span>
      </div>
    );
  }

  return (
    <NavLink
      to={item.path}
      onClick={onNavigate}
      className={({ isActive }) =>
        cn(
          "flex min-h-[44px] w-full items-center gap-3 rounded-xl px-3.5 py-2.5 text-sm transition-colors duration-150",
          "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-sidebar",
          isActive
            ? "bg-accent-surface font-semibold text-accent"
            : "font-medium text-foreground-secondary hover:bg-surface-secondary hover:text-foreground",
        )
      }
    >
      <Icon className="h-5 w-5 shrink-0" aria-hidden="true" />
      <span className="truncate">{item.label}</span>
    </NavLink>
  );
}
