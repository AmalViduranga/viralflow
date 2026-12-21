import { PanelLeftClose, PanelLeftOpen } from "lucide-react";

import { getNavItemsByGroup, NAV_GROUPS } from "@/app/routes";
import { NavigationItem } from "@/components/layout/NavigationItem";
import { Button, Logo } from "@/components/ui";
import { cn } from "@/lib/cn";

export interface DesktopSidebarProps {
  readonly collapsed: boolean;
  readonly onToggleCollapse: () => void;
}

export function DesktopSidebar({ collapsed, onToggleCollapse }: DesktopSidebarProps) {
  const toggleLabel = collapsed ? "Expand sidebar" : "Collapse sidebar";

  return (
    <aside
      aria-label="Primary sidebar"
      data-collapsed={collapsed ? "true" : "false"}
      className={cn(
        "hidden shrink-0 flex-col border-r border-border bg-sidebar transition-[width] duration-200 md:flex",
        collapsed ? "w-[76px]" : "w-[232px]",
      )}
    >
      <div
        className={cn(
          "flex h-[68px] shrink-0 items-center border-b border-border/60",
          collapsed ? "justify-center px-2" : "justify-between px-5",
        )}
      >
        <Logo variant={collapsed ? "mark" : "wordmark"} size="md" />
        {!collapsed && (
          <Button
            variant="ghost"
            size="icon"
            onClick={onToggleCollapse}
            aria-label={toggleLabel}
            aria-expanded={!collapsed}
            title={toggleLabel}
            className="h-9 w-9"
          >
            <PanelLeftClose className="h-4 w-4" aria-hidden="true" />
          </Button>
        )}
      </div>

      <nav
        aria-label="Main navigation"
        className={cn(
          "flex flex-1 flex-col gap-5 py-5",
          collapsed ? "overflow-visible px-2" : "overflow-y-auto px-3",
        )}
      >
        {NAV_GROUPS.map((group) => {
          const items = getNavItemsByGroup(group.id);
          return (
            <div key={group.id} className="flex flex-col gap-1">
              {!collapsed && (
                <p className="px-3 pb-1 text-[11px] font-semibold uppercase tracking-wider text-foreground-muted">
                  {group.label}
                </p>
              )}
              {items.map((item) => (
                <NavigationItem
                  key={item.id}
                  item={item}
                  variant={collapsed ? "sidebar-collapsed" : "sidebar"}
                />
              ))}
            </div>
          );
        })}
      </nav>

      {collapsed && (
        <div className="flex items-center justify-center border-t border-border/60 py-3">
          <Button
            variant="ghost"
            size="icon"
            onClick={onToggleCollapse}
            aria-label={toggleLabel}
            aria-expanded={!collapsed}
            title={toggleLabel}
            className="h-10 w-10"
          >
            <PanelLeftOpen className="h-4 w-4" aria-hidden="true" />
          </Button>
        </div>
      )}
    </aside>
  );
}
