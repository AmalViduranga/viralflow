import { RefreshCw } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { Outlet } from "react-router";

import { DesktopSidebar } from "@/components/layout/DesktopSidebar";
import { MobileBottomNavigation } from "@/components/layout/MobileBottomNavigation";
import { TopHeader } from "@/components/layout/TopHeader";
import { Alert, Button } from "@/components/ui";
import { ActiveChannelProvider } from "@/features/channels/ActiveChannelProvider";
import { PwaStatusBar } from "@/features/pwa/PwaStatusBar";
import { useAuth } from "@/hooks/useAuth";
import { readSidebarCollapsed, writeSidebarCollapsed } from "@/lib/sidebar";
import type { ChannelsApiClient } from "@/services/channelsApi";

export interface AppShellProps {
  readonly channelsApi?: ChannelsApiClient;
}

export function AppShell({ channelsApi }: AppShellProps = {}) {
  const { isBackendDegraded, error, revalidateSession } = useAuth();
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
    <ActiveChannelProvider api={channelsApi}>
      <div className="flex min-h-[100dvh] w-full bg-background text-foreground">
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
            <PwaStatusBar />
            {isBackendDegraded && (
              <div className="mx-auto w-full max-w-6xl px-4 pt-4 sm:px-6 lg:px-8">
                <Alert variant="warning" title="Connection interrupted">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <span>
                      {error?.message ??
                        "Temporarily unable to verify your session. Your workspace remains open."}
                    </span>
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      onClick={() => {
                        void revalidateSession();
                      }}
                    >
                      <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                      <span>Retry</span>
                    </Button>
                  </div>
                </Alert>
              </div>
            )}
            <Outlet />
          </main>
        </div>

        <MobileBottomNavigation />
      </div>
    </ActiveChannelProvider>
  );
}
