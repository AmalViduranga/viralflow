import {
  Archive,
  Check,
  ChevronDown,
  Layers,
  Loader2,
  Plus,
  RefreshCw,
  Search,
  Settings2,
  Tv,
} from "lucide-react";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router";

import { channelDetailPath, channelEditPath, ROUTES } from "@/app/routes";
import { Badge, Button, ConfirmDialog } from "@/components/ui";
import { CHANNEL_STATUS_META, getChannelInitials } from "@/features/channels/channelFormatters";
import { useActiveChannel } from "@/hooks/useActiveChannel";
import { cn } from "@/lib/cn";
import type { ChannelListItem } from "@/types/channels";

type PendingAction =
  | { type: "select_channel"; channel: ChannelListItem }
  | { type: "select_all" }
  | { type: "navigate"; to: string };

export function ChannelSelector() {
  const {
    selectedChannelId,
    selectedChannel,
    channels,
    totalChannelsCount,
    hasMoreChannels,
    isLoading,
    isLoadingMore,
    isError,
    errorMessage,
    selectChannel,
    loadMoreChannels,
    searchChannels,
    refreshChannels,
    hasUnsavedChanges,
  } = useActiveChannel();

  const navigate = useNavigate();
  const { pathname } = useLocation();

  const [open, setOpen] = useState(false);
  const [searchTerm, setSearchTerm] = useState("");
  const [serverSearchState, setServerSearchState] = useState<{
    query: string;
    items: readonly ChannelListItem[];
    loading: boolean;
  }>({ query: "", items: [], loading: false });
  const [showArchived, setShowArchived] = useState(false);
  const [pendingAction, setPendingAction] = useState<PendingAction | null>(null);

  const containerRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const menuId = useId();
  const searchId = useId();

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

  const normalizedSearch = searchTerm.trim().toLowerCase();
  const shouldServerSearch = open && hasMoreChannels && normalizedSearch.length > 0;

  useEffect(() => {
    if (!shouldServerSearch) return;
    const controller = new AbortController();
    const currentQuery = normalizedSearch;
    const timer = window.setTimeout(() => {
      setServerSearchState({ query: currentQuery, items: [], loading: true });
      void searchChannels(currentQuery, controller.signal)
        .then((items) => {
          if (!controller.signal.aborted) {
            setServerSearchState({ query: currentQuery, items, loading: false });
          }
        })
        .catch(() => {
          if (!controller.signal.aborted) {
            setServerSearchState({ query: currentQuery, items: [], loading: false });
          }
        });
    }, 220);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [normalizedSearch, searchChannels, shouldServerSearch]);

  const { primaryChannels, archivedChannels, isSearchingServer } = useMemo(() => {
    if (shouldServerSearch && serverSearchState.query === normalizedSearch) {
      return {
        primaryChannels: serverSearchState.items.filter((ch) => ch.status !== "archived"),
        archivedChannels: serverSearchState.items.filter((ch) => ch.status === "archived"),
        isSearchingServer: serverSearchState.loading,
      };
    }
    const filtered = normalizedSearch
      ? channels.filter(
          (ch) =>
            ch.display_name.toLowerCase().includes(normalizedSearch) ||
            ch.slug.toLowerCase().includes(normalizedSearch),
        )
      : channels;

    return {
      primaryChannels: filtered.filter((ch) => ch.status !== "archived"),
      archivedChannels: filtered.filter((ch) => ch.status === "archived"),
      isSearchingServer: shouldServerSearch,
    };
  }, [channels, normalizedSearch, serverSearchState, shouldServerSearch]);

  function executeAction(action: PendingAction) {
    setOpen(false);
    setSearchTerm("");

    if (action.type === "navigate") {
      void navigate(action.to);
      return;
    }

    if (action.type === "select_all") {
      selectChannel(null);
      if (/^\/channels\/.+/.test(pathname)) {
        void navigate(ROUTES.CHANNELS);
      }
      return;
    }

    // Select a specific channel
    const ch = action.channel;
    selectChannel(ch.id);
    if (/^\/channels\/[^/]+\/edit\/?$/.test(pathname)) {
      void navigate(ch.status === "archived" ? channelDetailPath(ch.id) : channelEditPath(ch.id));
    } else if (/^\/channels\/.+/.test(pathname)) {
      void navigate(channelDetailPath(ch.id));
    }
  }

  function requestAction(action: PendingAction) {
    if (hasUnsavedChanges()) {
      setOpen(false);
      setPendingAction(action);
      return;
    }
    executeAction(action);
  }

  function handleConfirmDiscard() {
    const action = pendingAction;
    setPendingAction(null);
    if (action) {
      executeAction(action);
    }
  }

  const triggerLabel = isLoading
    ? "Channels…"
    : selectedChannel
      ? selectedChannel.display_name
      : totalChannelsCount > 0
        ? "All Channels"
        : "No channels";

  const selectedStatusMeta = selectedChannel ? CHANNEL_STATUS_META[selectedChannel.status] : null;

  return (
    <>
      <div ref={containerRef} className="relative">
        <Button
          ref={triggerRef}
          type="button"
          variant="secondary"
          size="sm"
          onClick={() => setOpen((prev) => !prev)}
          aria-haspopup="menu"
          aria-expanded={open}
          aria-controls={menuId}
          aria-label={`Channel selector: ${triggerLabel}`}
          className="min-h-[40px] max-w-[132px] gap-1.5 px-2 sm:max-w-[220px] sm:gap-2 sm:px-3"
        >
          {selectedChannel ? (
            <span
              aria-hidden="true"
              className="flex h-5 w-5 shrink-0 items-center justify-center rounded-md bg-accent-surface font-display text-[10px] font-bold text-accent"
            >
              {getChannelInitials(selectedChannel.display_name)}
            </span>
          ) : (
            <Tv className="h-4 w-4 shrink-0 text-accent" aria-hidden="true" />
          )}
          <span className="truncate text-xs font-medium">{triggerLabel}</span>
          {selectedStatusMeta && (
            <span
              aria-hidden="true"
              className={cn(
                "hidden h-2 w-2 shrink-0 rounded-full sm:inline-block",
                selectedStatusMeta.dotClassName,
              )}
            />
          )}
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
            className="fixed inset-x-3 top-[64px] z-40 rounded-2xl border border-border bg-card p-3 shadow-[var(--vf-shadow-card)] sm:absolute sm:inset-x-auto sm:right-0 sm:top-full sm:mt-2 sm:w-80 sm:max-w-[calc(100vw-2rem)]"
          >
            <div className="flex items-center justify-between gap-2 pb-2">
              <span className="text-xs font-semibold text-foreground">Workspace Channel</span>
              <Badge variant={totalChannelsCount > 0 ? "accent" : "default"}>
                {totalChannelsCount} {totalChannelsCount === 1 ? "channel" : "channels"}
              </Badge>
            </div>

            {/* Search filter */}
            {channels.length > 0 && (
              <div className="relative mb-2.5">
                <label htmlFor={searchId} className="sr-only">
                  Search workspace channels
                </label>
                <Search
                  className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-foreground-muted"
                  aria-hidden="true"
                />
                <input
                  ref={searchInputRef}
                  id={searchId}
                  type="search"
                  value={searchTerm}
                  onChange={(e) => setSearchTerm(e.target.value)}
                  placeholder="Search channels..."
                  className="flex h-9 w-full rounded-lg border border-border bg-background pl-8 pr-2.5 text-xs text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
                />
              </div>
            )}

            {/* Error state */}
            {isError && (
              <div className="mb-2 rounded-xl border border-[var(--vf-error-border)] bg-[var(--vf-error-bg)] p-2.5 text-xs text-[var(--vf-error-fg)]">
                <p>{errorMessage ?? "Unable to load channels right now."}</p>
                <button
                  type="button"
                  onClick={() => void refreshChannels()}
                  className="mt-1.5 inline-flex cursor-pointer items-center gap-1 font-semibold underline"
                >
                  <RefreshCw className="h-3 w-3" aria-hidden="true" />
                  <span>Retry</span>
                </button>
              </div>
            )}

            {/* Loading state */}
            {isLoading && channels.length === 0 ? (
              <div className="flex items-center gap-2 py-4 text-xs text-foreground-muted">
                <Loader2 className="h-4 w-4 animate-spin text-accent" aria-hidden="true" />
                <span>Loading channels…</span>
              </div>
            ) : totalChannelsCount === 0 && !isError ? (
              <p className="py-2 text-xs leading-relaxed text-foreground-secondary">
                No channels are configured yet. Create your first brand channel to start managing
                preferences and schedules.
              </p>
            ) : (
              <div className="max-h-64 space-y-1 overflow-y-auto pr-0.5">
                {/* All Channels workspace option */}
                <button
                  type="button"
                  role="menuitemradio"
                  aria-checked={selectedChannelId === null}
                  onClick={() => requestAction({ type: "select_all" })}
                  className={cn(
                    "flex min-h-[40px] w-full cursor-pointer items-center justify-between gap-2 rounded-xl px-2.5 py-2 text-left text-xs transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]",
                    selectedChannelId === null
                      ? "bg-accent-surface font-semibold text-accent"
                      : "text-foreground hover:bg-surface-secondary",
                  )}
                >
                  <span className="flex items-center gap-2">
                    <Layers className="h-4 w-4 shrink-0" aria-hidden="true" />
                    <span>All Channels</span>
                  </span>
                  {selectedChannelId === null && (
                    <Check className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  )}
                </button>

                {/* Active, Draft, Paused channels */}
                {primaryChannels.map((ch) => {
                  const statusMeta = CHANNEL_STATUS_META[ch.status];
                  const isSelected = selectedChannelId === ch.id;
                  return (
                    <button
                      key={ch.id}
                      type="button"
                      role="menuitemradio"
                      aria-checked={isSelected}
                      onClick={() => requestAction({ type: "select_channel", channel: ch })}
                      className={cn(
                        "flex min-h-[44px] w-full cursor-pointer items-center justify-between gap-2 rounded-xl px-2.5 py-2 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]",
                        isSelected
                          ? "bg-accent-surface text-foreground"
                          : "text-foreground hover:bg-surface-secondary",
                      )}
                    >
                      <div className="flex min-w-0 items-center gap-2.5">
                        <span
                          aria-hidden="true"
                          className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border border-border bg-background font-display text-[11px] font-bold text-accent"
                        >
                          {getChannelInitials(ch.display_name)}
                        </span>
                        <div className="min-w-0">
                          <p className="truncate text-xs font-semibold text-foreground">
                            {ch.display_name}
                          </p>
                          <p className="truncate font-mono text-[10px] text-foreground-muted">
                            /{ch.slug}
                          </p>
                        </div>
                      </div>
                      <div className="flex shrink-0 items-center gap-1.5">
                        <Badge variant={statusMeta.variant}>{statusMeta.label}</Badge>
                        {isSelected && (
                          <Check className="h-3.5 w-3.5 text-accent" aria-hidden="true" />
                        )}
                      </div>
                    </button>
                  );
                })}

                {isSearchingServer ? (
                  <div className="flex items-center justify-center gap-2 py-3 text-xs text-foreground-muted">
                    <Loader2 className="h-3.5 w-3.5 animate-spin text-accent" aria-hidden="true" />
                    <span>Searching all channels…</span>
                  </div>
                ) : (
                  primaryChannels.length === 0 &&
                  archivedChannels.length === 0 &&
                  normalizedSearch && (
                    <p className="py-3 text-center text-xs text-foreground-muted">
                      No channels match &ldquo;{searchTerm.trim()}&rdquo;.
                    </p>
                  )
                )}

                {/* Explicit Archived section */}
                {archivedChannels.length > 0 && (
                  <div className="border-t border-border/70 pt-1.5">
                    <button
                      type="button"
                      aria-expanded={showArchived || Boolean(normalizedSearch)}
                      onClick={() => setShowArchived((prev) => !prev)}
                      className="flex min-h-[34px] w-full cursor-pointer items-center justify-between rounded-lg px-2 text-[11px] font-medium text-foreground-muted hover:bg-surface-secondary hover:text-foreground"
                    >
                      <span className="inline-flex items-center gap-1.5">
                        <Archive className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>Archived ({archivedChannels.length})</span>
                      </span>
                      <ChevronDown
                        className={cn(
                          "h-3.5 w-3.5 transition-transform",
                          (showArchived || Boolean(normalizedSearch)) && "rotate-180",
                        )}
                        aria-hidden="true"
                      />
                    </button>

                    {(showArchived || Boolean(normalizedSearch)) && (
                      <div className="mt-1 space-y-1">
                        {archivedChannels.map((ch) => {
                          const isSelected = selectedChannelId === ch.id;
                          return (
                            <button
                              key={ch.id}
                              type="button"
                              role="menuitemradio"
                              aria-checked={isSelected}
                              onClick={() => requestAction({ type: "select_channel", channel: ch })}
                              className={cn(
                                "flex min-h-[40px] w-full cursor-pointer items-center justify-between gap-2 rounded-xl px-2.5 py-1.5 text-left opacity-85 transition-colors hover:bg-surface-secondary",
                                isSelected && "bg-accent-surface opacity-100",
                              )}
                            >
                              <div className="flex min-w-0 items-center gap-2">
                                <span
                                  aria-hidden="true"
                                  className="flex h-6 w-6 shrink-0 items-center justify-center rounded-md border border-border bg-background font-display text-[10px] font-bold text-foreground-muted"
                                >
                                  {getChannelInitials(ch.display_name)}
                                </span>
                                <span className="truncate text-xs text-foreground">
                                  {ch.display_name}
                                </span>
                              </div>
                              <Badge variant="error">Archived</Badge>
                            </button>
                          );
                        })}
                      </div>
                    )}
                  </div>
                )}

                {/* Bounded pagination loader */}
                {hasMoreChannels && !normalizedSearch && (
                  <button
                    type="button"
                    disabled={isLoadingMore}
                    onClick={() => void loadMoreChannels()}
                    className="mt-1 flex min-h-[36px] w-full cursor-pointer items-center justify-center gap-1.5 rounded-lg border border-border bg-surface-secondary/50 text-xs font-medium text-foreground-secondary hover:bg-surface-secondary hover:text-foreground disabled:opacity-50"
                  >
                    {isLoadingMore && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                    <span>
                      {isLoadingMore
                        ? "Loading more…"
                        : `Load more (${channels.length} of ${totalChannelsCount})`}
                    </span>
                  </button>
                )}
              </div>
            )}

            {/* Footer workspace actions */}
            <div className="mt-2.5 flex flex-col gap-1 border-t border-border pt-2.5">
              <button
                type="button"
                role="menuitem"
                onClick={() => requestAction({ type: "navigate", to: ROUTES.CHANNEL_NEW })}
                className="flex min-h-[38px] w-full cursor-pointer items-center gap-2 rounded-lg px-2.5 text-xs font-semibold text-accent transition-colors hover:bg-accent-surface focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              >
                <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Create Channel</span>
              </button>
              <button
                type="button"
                role="menuitem"
                onClick={() => requestAction({ type: "navigate", to: ROUTES.CHANNELS })}
                className="flex min-h-[38px] w-full cursor-pointer items-center justify-between rounded-lg px-2.5 text-xs font-medium text-foreground-secondary transition-colors hover:bg-surface-secondary hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
              >
                <span className="inline-flex items-center gap-2">
                  <Settings2 className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Manage Channels</span>
                </span>
                <span aria-hidden="true">&rarr;</span>
              </button>
            </div>
          </div>
        )}
      </div>

      <ConfirmDialog
        open={Boolean(pendingAction)}
        title="Discard unsaved changes?"
        description="You have unsaved edits in the channel setup wizard. Switching channels now will discard changes made since your last save."
        confirmLabel="Discard and switch"
        variant="warning"
        onCancel={() => setPendingAction(null)}
        onConfirm={handleConfirmDiscard}
      />
    </>
  );
}
