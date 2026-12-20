import { LogIn, MoreHorizontal, X } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { Link, useLocation } from "react-router";

import { MOBILE_PRIMARY_NAV_ITEMS, MOBILE_SECONDARY_NAV_ITEMS, ROUTES } from "@/app/routes";
import { NavigationItem } from "@/components/layout/NavigationItem";
import { Button } from "@/components/ui";
import { cn } from "@/lib/cn";

export function MobileBottomNavigation() {
  const [moreOpen, setMoreOpen] = useState(false);
  const moreTriggerRef = useRef<HTMLButtonElement>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const dialogTitleId = useId();
  const { pathname } = useLocation();

  const isSecondaryActive = MOBILE_SECONDARY_NAV_ITEMS.some((item) => item.path === pathname);

  useEffect(() => {
    if (!moreOpen) return;

    closeButtonRef.current?.focus();

    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        event.preventDefault();
        setMoreOpen(false);
        moreTriggerRef.current?.focus();
      }
    }

    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [moreOpen]);

  function closeSheetAndRestoreFocus() {
    setMoreOpen(false);
    moreTriggerRef.current?.focus();
  }

  return (
    <>
      {moreOpen && (
        <div className="fixed inset-0 z-50 md:hidden">
          <div
            aria-hidden="true"
            onClick={closeSheetAndRestoreFocus}
            className="fixed inset-0 bg-black/60 backdrop-blur-xs"
          />
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby={dialogTitleId}
            className="fixed inset-x-0 bottom-0 z-50 rounded-t-2xl border-t border-border bg-card px-4 pt-4 pb-[calc(1.25rem+env(safe-area-inset-bottom))] shadow-[var(--vf-shadow-card)]"
          >
            <div className="mb-3 flex items-center justify-between">
              <h2
                id={dialogTitleId}
                className="font-display text-base font-semibold text-foreground"
              >
                More destinations
              </h2>
              <Button
                ref={closeButtonRef}
                variant="ghost"
                size="icon"
                onClick={closeSheetAndRestoreFocus}
                aria-label="Close more menu"
                className="h-11 w-11"
              >
                <X className="h-5 w-5" aria-hidden="true" />
              </Button>
            </div>

            <nav aria-label="Secondary navigation" className="flex flex-col gap-1.5">
              {MOBILE_SECONDARY_NAV_ITEMS.map((item) => (
                <NavigationItem
                  key={item.id}
                  item={item}
                  variant="mobile-sheet"
                  onNavigate={() => setMoreOpen(false)}
                />
              ))}
              <Link
                to={ROUTES.LOGIN}
                onClick={() => setMoreOpen(false)}
                className="flex min-h-[44px] w-full items-center gap-3 rounded-xl px-3.5 py-2.5 text-sm font-medium text-foreground-secondary transition-colors hover:bg-surface-secondary hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              >
                <LogIn className="h-5 w-5 shrink-0" aria-hidden="true" />
                <span>Sign-in screen preview</span>
              </Link>
            </nav>
          </div>
        </div>
      )}

      <nav
        aria-label="Mobile navigation"
        className="fixed inset-x-0 bottom-0 z-40 flex items-center justify-around gap-1 border-t border-border bg-sidebar/95 px-2 pt-1.5 pb-[calc(0.5rem+env(safe-area-inset-bottom))] backdrop-blur-sm md:hidden"
      >
        {MOBILE_PRIMARY_NAV_ITEMS.map((item) => (
          <NavigationItem key={item.id} item={item} variant="mobile-tab" />
        ))}

        <button
          ref={moreTriggerRef}
          type="button"
          onClick={() => setMoreOpen((prev) => !prev)}
          aria-expanded={moreOpen}
          aria-haspopup="dialog"
          aria-label="More navigation options"
          className={cn(
            "flex min-h-[44px] min-w-[44px] flex-1 cursor-pointer flex-col items-center justify-center gap-1 rounded-lg px-1 py-1.5 text-[11px] font-medium transition-colors duration-150",
            "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-sidebar",
            isSecondaryActive || moreOpen
              ? "font-semibold text-accent"
              : "text-foreground-secondary hover:bg-surface-secondary hover:text-foreground",
          )}
        >
          <MoreHorizontal className="h-5 w-5 shrink-0" aria-hidden="true" />
          <span>More</span>
        </button>
      </nav>
    </>
  );
}
