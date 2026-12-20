import { useCallback, useEffect, useRef, useState } from "react";
import { Outlet } from "react-router";

import { DesktopSidebar } from "@/components/layout/DesktopSidebar";
import { MobileBottomNavigation } from "@/components/layout/MobileBottomNavigation";
import { TopHeader } from "@/components/layout/TopHeader";
import { readSidebarCollapsed, writeSidebarCollapsed } from "@/lib/sidebar";

export function AppShell() {
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(() => readSidebarCollapsed());
  const shouldPersistRef = useRef(false);

  useEffect(() => {
    if (shouldPersistRef.current) {
      writeSidebarCollapsed(sidebarCollapsed);
    }
  }, [sidebarCollapsed]);

  const handleToggleCollapse = useCallback(() => {
    shouldPersistRef.current = true;
    setSidebarCollapsed((current) => !current);
  }, []);

  return (
    <div className="flex min-h-screen w-full bg-background text-foreground">
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:fixed focus:top-3 focus:left-3 focus:z-50 focus:rounded-lg focus:bg-primary focus:px-4 focus:py-2.5 focus:text-sm focus:font-semibold focus:text-primary-foreground focus:shadow-lg focus:outline-none focus:ring-2 focus:ring-[var(--vf-focus-ring)]"
      >
        Skip to main content
      </a>

      <DesktopSidebar collapsed={sidebarCollapsed} onToggleCollapse={handleToggleCollapse} />

      <div className="flex min-w-0 flex-1 flex-col">
        <TopHeader />
        <main id="main-content" tabIndex={-1} className="min-w-0 flex-1 focus:outline-none">
          <Outlet />
        </main>
      </div>

      <MobileBottomNavigation />
    </div>
  );
}
