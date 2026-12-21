import { ChevronRight } from "lucide-react";
import { useLocation } from "react-router";

import { getRouteTitle } from "@/app/routes";
import { AccountMenu } from "@/components/layout/AccountMenu";
import { ChannelSelector } from "@/components/layout/ChannelSelector";
import { Logo, ThemeToggle } from "@/components/ui";

export function TopHeader() {
  const { pathname } = useLocation();
  const routeTitle = getRouteTitle(pathname);

  return (
    <header className="sticky top-0 z-30 flex min-h-[60px] shrink-0 items-center justify-between gap-2 border-b border-border bg-sidebar/95 px-3 pt-[env(safe-area-inset-top)] backdrop-blur-sm sm:px-6 md:min-h-[68px]">
      <div className="flex min-w-0 items-center gap-2.5">
        <div className="md:hidden">
          <Logo variant="wordmark" size="sm" />
        </div>
        <div className="hidden min-w-0 items-center gap-2 text-sm md:flex">
          <span className="text-foreground-muted">Workspace</span>
          <ChevronRight className="h-4 w-4 shrink-0 text-foreground-muted" aria-hidden="true" />
          <span className="truncate font-medium text-foreground">{routeTitle}</span>
        </div>
      </div>

      <div className="flex shrink-0 items-center gap-1.5 sm:gap-2.5">
        <ChannelSelector />
        <ThemeToggle />
        <AccountMenu />
      </div>
    </header>
  );
}
