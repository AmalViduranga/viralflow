import { ChevronDown, Tv } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { Link } from "react-router";

import { ROUTES } from "@/app/routes";
import { Badge, Button } from "@/components/ui";
import { cn } from "@/lib/cn";

export function ChannelSelector() {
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
        size="sm"
        onClick={() => setOpen((prev) => !prev)}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={menuId}
        className="min-h-[38px] max-w-[170px] gap-2 px-2.5 sm:max-w-[220px] sm:px-3"
      >
        <Tv className="h-4 w-4 shrink-0 text-accent" aria-hidden="true" />
        <span className="truncate text-xs font-medium">No channels</span>
        <ChevronDown
          className={cn(
            "h-3.5 w-3.5 shrink-0 text-foreground-muted transition-transform",
            open && "rotate-180",
          )}
          aria-hidden="true"
        />
      </Button>

      {open && (
        <div
          id={menuId}
          role="menu"
          aria-label="Channel selector"
          className="absolute right-0 top-full z-40 mt-2 w-72 max-w-[calc(100vw-2rem)] rounded-xl border border-border bg-card p-3 shadow-[var(--vf-shadow-card)]"
        >
          <div className="flex items-center justify-between gap-2 pb-2">
            <span className="text-xs font-semibold text-foreground">Channels</span>
            <Badge variant="default">0 connected</Badge>
          </div>
          <p className="text-xs leading-relaxed text-foreground-secondary">
            No channels are configured yet. Multi-channel management (starting with TwistLoop) will
            connect after backend channel APIs are added.
          </p>
          <div className="mt-3 border-t border-border pt-2.5">
            <Link
              to={ROUTES.CHANNELS}
              role="menuitem"
              onClick={() => setOpen(false)}
              className="flex min-h-[36px] items-center justify-between rounded-lg px-2.5 text-xs font-medium text-accent transition-colors hover:bg-accent-surface focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
            >
              <span>View Channels workspace</span>
              <span aria-hidden="true">&rarr;</span>
            </Link>
          </div>
        </div>
      )}
    </div>
  );
}
