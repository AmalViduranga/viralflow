import { MoreHorizontal, X } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { useLocation } from "react-router";

import { MOBILE_PRIMARY_NAV_ITEMS, MOBILE_SECONDARY_NAV_ITEMS } from "@/app/routes";
import { NavigationItem } from "@/components/layout/NavigationItem";
import { Button } from "@/components/ui";
import { cn } from "@/lib/cn";

export function MobileBottomNavigation() {
  const { pathname } = useLocation();
  const [moreOpenPath, setMoreOpenPath] = useState<string | null>(null);
  const moreOpen = moreOpenPath === pathname;
  const moreTriggerRef = useRef<HTMLButtonElement>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const dialogTitleId = useId();

  const isSecondaryActive = MOBILE_SECONDARY_NAV_ITEMS.some(
    (item) => pathname === item.path || pathname.startsWith(`${item.path}/`),
  );

  useEffect(() => {
    if (!moreOpen) return;

    closeButtonRef.current?.focus();

    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        event.preventDefault();
        setMoreOpenPath(null);
        moreTriggerRef.current?.focus();
        return;
      }

      // Trap keyboard focus inside the More modal dialog while open.
      if (event.key === "Tab" && dialogRef.current) {
        const focusable = dialogRef.current.querySelectorAll<HTMLElement>(
          'a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])',
        );
        if (focusable.length === 0) return;
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last?.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first?.focus();
        }
      }
    }

    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [moreOpen]);

  function closeSheetAndRestoreFocus() {
    setMoreOpenPath(null);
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
            ref={dialogRef}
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
                More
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
                  onNavigate={() => setMoreOpenPath(null)}
                />
              ))}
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
          onClick={() => setMoreOpenPath((prev) => (prev === pathname ? null : pathname))}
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
