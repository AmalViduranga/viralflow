import { LogIn, MonitorSmartphone, SlidersHorizontal, User } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { Link } from "react-router";

import { ROUTES } from "@/app/routes";
import { Badge, Button } from "@/components/ui";

export function AccountMenu() {
  const [open, setOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuId = useId();

  useEffect(() => {
    if (!open) return;

    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        event.preventDefault();
        setOpen(false);
        triggerRef.current?.focus();
      }
    }

    function handlePointerDown(event: MouseEvent) {
      if (containerRef.current && !containerRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    }

    document.addEventListener("keydown", handleKeyDown);
    document.addEventListener("mousedown", handlePointerDown);
    return () => {
      document.removeEventListener("keydown", handleKeyDown);
      document.removeEventListener("mousedown", handlePointerDown);
    };
  }, [open]);

  return (
    <div ref={containerRef} className="relative">
      <Button
        ref={triggerRef}
        variant="secondary"
        size="icon"
        onClick={() => setOpen((prev) => !prev)}
        aria-label="Account menu"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={menuId}
        className="h-10 w-10 rounded-full"
      >
        <User className="h-4 w-4" aria-hidden="true" />
      </Button>

      {open && (
        <div
          id={menuId}
          role="menu"
          aria-label="Administrator account menu"
          className="absolute right-0 top-full z-40 mt-2 w-64 max-w-[calc(100vw-2rem)] rounded-xl border border-border bg-card p-2 shadow-[var(--vf-shadow-card)]"
        >
          <div className="border-b border-border px-2.5 py-2">
            <div className="flex items-center justify-between gap-2">
              <p className="text-xs font-semibold text-foreground">Administrator</p>
              <Badge variant="warning">Not signed in</Badge>
            </div>
            <p className="mt-1 text-[11px] text-foreground-muted">
              Cookie authentication integration arrives in VF-020.
            </p>
          </div>

          <div className="mt-1.5 flex flex-col gap-0.5">
            <Link
              to={ROUTES.SESSIONS}
              role="menuitem"
              onClick={() => setOpen(false)}
              className="flex min-h-[40px] items-center gap-2.5 rounded-lg px-2.5 text-xs font-medium text-foreground-secondary transition-colors hover:bg-surface-secondary hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
            >
              <MonitorSmartphone className="h-4 w-4 shrink-0" aria-hidden="true" />
              <span>Sessions</span>
            </Link>
            <Link
              to={ROUTES.SETTINGS}
              role="menuitem"
              onClick={() => setOpen(false)}
              className="flex min-h-[40px] items-center gap-2.5 rounded-lg px-2.5 text-xs font-medium text-foreground-secondary transition-colors hover:bg-surface-secondary hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
            >
              <SlidersHorizontal className="h-4 w-4 shrink-0" aria-hidden="true" />
              <span>Settings</span>
            </Link>
            <Link
              to={ROUTES.LOGIN}
              role="menuitem"
              onClick={() => setOpen(false)}
              className="flex min-h-[40px] items-center gap-2.5 rounded-lg px-2.5 text-xs font-medium text-accent transition-colors hover:bg-accent-surface focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
            >
              <LogIn className="h-4 w-4 shrink-0" aria-hidden="true" />
              <span>Sign-in screen preview</span>
            </Link>
          </div>
        </div>
      )}
    </div>
  );
}
