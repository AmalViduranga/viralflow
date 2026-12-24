import { ChevronLeft, ChevronRight, Filter, Plus, RefreshCw, Search, Tv, X } from "lucide-react";
import { useEffect, useId, useMemo, useState } from "react";
import { Link } from "react-router";

import { ROUTES } from "@/app/routes";

import { PageContainer } from "@/components/layout/PageContainer";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  Skeleton,
} from "@/components/ui";
import { ChannelCard } from "@/features/channels/ChannelCard";
import {
  formatChannelMutationError,
  LIFECYCLE_ACTION_META,
} from "@/features/channels/channelFormatters";
import {
  ChannelLifecycleDialog,
  type PendingLifecycleConfirmation,
} from "@/features/channels/ChannelLifecycleDialog";
import {
  useChannelLifecycleMutation,
  useChannelsList,
  useNicheCatalog,
} from "@/features/channels/useChannels";
import { cn } from "@/lib/cn";
import { isApiError, isAuthFailureError } from "@/services/apiError";
import { channelsApi as defaultChannelsApi, type ChannelsApiClient } from "@/services/channelsApi";
import type {
  ChannelLifecycleAction,
  ChannelListItem,
  ChannelListParams,
  ChannelStatus,
} from "@/types/channels";

const DEFAULT_PAGE_LIMIT = 12;
const SEARCH_DEBOUNCE_MS = 300;

type StatusTabValue = "all" | ChannelStatus;

export interface ChannelsDashboardPageProps {
  readonly api?: ChannelsApiClient;
  readonly pageLimit?: number;
}

export function ChannelsDashboardPage({
  api = defaultChannelsApi,
  pageLimit = DEFAULT_PAGE_LIMIT,
}: ChannelsDashboardPageProps) {
  const [statusTab, setStatusTab] = useState<StatusTabValue>("all");
  const [includeArchived, setIncludeArchived] = useState(false);
  const [selectedNiche, setSelectedNiche] = useState("");
  const [searchInput, setSearchInput] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [offset, setOffset] = useState(0);

  const [pendingAction, setPendingAction] = useState<PendingLifecycleConfirmation | null>(null);
  const [feedbackSuccess, setFeedbackSuccess] = useState<string | null>(null);
  const [feedbackError, setFeedbackError] = useState<string | null>(null);

  const searchInputId = useId();
  const nicheSelectId = useId();
  const archivedToggleId = useId();

  useEffect(() => {
    const trimmed = searchInput.trim();
    if (trimmed === debouncedSearch) {
      return;
    }
    const timer = globalThis.setTimeout(() => {
      setDebouncedSearch(trimmed);
      setOffset(0);
    }, SEARCH_DEBOUNCE_MS);
    return () => {
      globalThis.clearTimeout(timer);
    };
  }, [debouncedSearch, searchInput]);

  const queryParams = useMemo<ChannelListParams>(
    () => ({
      status: statusTab === "all" ? null : statusTab,
      include_archived: statusTab === "archived" ? true : includeArchived,
      niche: selectedNiche || null,
      search: debouncedSearch || null,
      limit: pageLimit,
      offset,
    }),
    [debouncedSearch, includeArchived, offset, pageLimit, selectedNiche, statusTab],
  );

  const listQuery = useChannelsList(queryParams, api);
  const nicheCatalogQuery = useNicheCatalog(api);
  const lifecycleMutation = useChannelLifecycleMutation(api);

  const data = listQuery.data;
  const items = data?.items ?? [];
  const counts = data?.counts_by_status ?? { draft: 0, active: 0, paused: 0, archived: 0 };
  const totalAllChannels = counts.draft + counts.active + counts.paused + counts.archived;
  const totalActiveScope = counts.draft + counts.active + counts.paused;
  const pagination = data?.pagination ?? { total: 0, limit: pageLimit, offset };
  const nicheCatalog = nicheCatalogQuery.data?.niches ?? [];

  const hasActiveFilters =
    statusTab !== "all" || includeArchived || selectedNiche !== "" || debouncedSearch !== "";

  const currentPageStart = pagination.total === 0 ? 0 : pagination.offset + 1;
  const currentPageEnd = Math.min(pagination.offset + items.length, pagination.total);
  const hasPreviousPage = pagination.offset > 0;
  const hasNextPage = pagination.offset + pagination.limit < pagination.total;

  function handleSelectStatusTab(nextTab: StatusTabValue) {
    setStatusTab(nextTab);
    setOffset(0);
    setFeedbackError(null);
  }

  function handleResetFilters() {
    setStatusTab("all");
    setIncludeArchived(false);
    setSelectedNiche("");
    setSearchInput("");
    setDebouncedSearch("");
    setOffset(0);
    setFeedbackError(null);
  }

  function handleRequestLifecycle(channel: ChannelListItem, action: ChannelLifecycleAction) {
    setFeedbackError(null);
    setFeedbackSuccess(null);
    setPendingAction({
      channelId: channel.id,
      channelName: channel.display_name,
      version: channel.version,
      action,
    });
  }

  async function handleConfirmLifecycle(reason?: string) {
    if (!pendingAction || lifecycleMutation.isPending) {
      return;
    }

    const target = pendingAction;
    setFeedbackError(null);
    setFeedbackSuccess(null);

    try {
      const updated = await lifecycleMutation.mutateAsync({
        channelId: target.channelId,
        action: target.action,
        version: target.version,
        reason,
      });
      setPendingAction(null);
      setFeedbackSuccess(
        `"${updated.display_name}" was ${LIFECYCLE_ACTION_META[target.action].successVerb}.`,
      );
    } catch (error) {
      setPendingAction(null);
      if (isApiError(error) && isAuthFailureError(error)) {
        return;
      }
      setFeedbackError(formatChannelMutationError(error));
    }
  }

  const loadErrorMessage =
    listQuery.isError && !isAuthFailureError(listQuery.error)
      ? formatChannelMutationError(listQuery.error)
      : null;

  const statusTabs: readonly {
    readonly value: StatusTabValue;
    readonly label: string;
    readonly count: number;
  }[] = [
    {
      value: "all",
      label: "All Channels",
      count: includeArchived ? totalAllChannels : totalActiveScope,
    },
    { value: "active", label: "Active", count: counts.active },
    { value: "draft", label: "Draft", count: counts.draft },
    { value: "paused", label: "Paused", count: counts.paused },
    { value: "archived", label: "Archived", count: counts.archived },
  ];

  return (
    <PageContainer
      title="Channels"
      description="Manage independent editorial brands, lifecycle states, and publishing readiness across YouTube Shorts and Facebook Reels."
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant="accent">
            {totalAllChannels} {totalAllChannels === 1 ? "channel" : "channels"}
          </Badge>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={listQuery.isFetching || lifecycleMutation.isPending}
            aria-label="Refresh channels"
            onClick={() => {
              setFeedbackError(null);
              void listQuery.refetch();
            }}
            className="min-h-[44px]"
          >
            <RefreshCw
              className={listQuery.isFetching ? "h-4 w-4 animate-spin" : "h-4 w-4"}
              aria-hidden="true"
            />
            <span className="hidden sm:inline">Refresh</span>
          </Button>
          <Link
            to={ROUTES.CHANNEL_NEW}
            className="inline-flex min-h-[44px] items-center justify-center gap-1.5 rounded-lg bg-primary px-4 text-sm font-medium text-primary-foreground shadow-[var(--vf-shadow-sm)] transition-colors hover:bg-primary-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-background"
          >
            <Plus className="h-4 w-4" aria-hidden="true" />
            <span>Create Channel</span>
          </Link>
        </div>
      }
    >
      {feedbackSuccess && (
        <Alert variant="success" title="Channel updated">
          {feedbackSuccess}
        </Alert>
      )}

      {feedbackError && (
        <Alert variant="error" title="Channel action failed">
          {feedbackError}
        </Alert>
      )}

      {/* Status summary tabs: horizontally scrollable single row on narrow screens */}
      <div className="-mx-1 overflow-x-auto px-1 pb-1">
        <div
          role="tablist"
          aria-label="Filter channels by status"
          className="inline-flex min-w-full flex-nowrap items-center gap-2 sm:flex sm:flex-wrap"
        >
          {statusTabs.map((tab) => {
            const isSelected = statusTab === tab.value;
            return (
              <button
                key={tab.value}
                type="button"
                role="tab"
                aria-selected={isSelected}
                onClick={() => handleSelectStatusTab(tab.value)}
                className={cn(
                  "inline-flex min-h-[40px] shrink-0 cursor-pointer items-center gap-1.5 whitespace-nowrap rounded-xl border px-3 text-xs font-medium transition-colors duration-150",
                  "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]",
                  isSelected
                    ? "border-accent/40 bg-accent-surface font-semibold text-accent"
                    : "border-border bg-card text-foreground-secondary hover:bg-surface-secondary hover:text-foreground",
                )}
              >
                <span>{tab.label}</span>
                <span
                  className={cn(
                    "rounded-full px-1.5 py-0.5 text-[11px] font-semibold",
                    isSelected
                      ? "bg-primary/20 text-accent"
                      : "bg-surface-secondary text-foreground-muted",
                  )}
                >
                  {tab.count}
                </span>
              </button>
            );
          })}
        </div>
      </div>

      {/* Compact search, niche filter, and archived visibility bar */}
      <div className="flex flex-col gap-2.5 sm:flex-row sm:flex-wrap sm:items-center">
        <div className="relative min-w-0 flex-1 sm:min-w-[220px]">
          <label htmlFor={searchInputId} className="sr-only">
            Search channels by name or slug
          </label>
          <Search
            className="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-foreground-muted"
            aria-hidden="true"
          />
          <input
            id={searchInputId}
            type="search"
            maxLength={80}
            value={searchInput}
            onChange={(event) => setSearchInput(event.target.value)}
            placeholder="Search channels..."
            className="flex h-11 w-full rounded-xl border border-border bg-card pl-10 pr-10 text-sm text-foreground placeholder:text-foreground-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
          />
          {searchInput && (
            <button
              type="button"
              aria-label="Clear search"
              onClick={() => {
                setSearchInput("");
                setDebouncedSearch("");
                setOffset(0);
              }}
              className="absolute right-2 top-1/2 inline-flex h-8 w-8 -translate-y-1/2 cursor-pointer items-center justify-center rounded-lg text-foreground-muted hover:bg-surface-secondary hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
            >
              <X className="h-4 w-4" aria-hidden="true" />
            </button>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="relative min-w-0 flex-1 sm:flex-none">
            <label htmlFor={nicheSelectId} className="sr-only">
              Filter by content niche
            </label>
            <Filter
              className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-foreground-muted"
              aria-hidden="true"
            />
            <select
              id={nicheSelectId}
              value={selectedNiche}
              onChange={(event) => {
                setSelectedNiche(event.target.value);
                setOffset(0);
              }}
              className="h-11 w-full min-w-[150px] cursor-pointer rounded-xl border border-border bg-card pl-9 pr-7 text-sm text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] sm:w-auto"
            >
              <option value="">All niches</option>
              {nicheCatalog.map((item) => (
                <option key={item.slug} value={item.slug}>
                  {item.label}
                </option>
              ))}
            </select>
          </div>

          {statusTab === "all" && (
            <label
              htmlFor={archivedToggleId}
              className="inline-flex min-h-[44px] shrink-0 cursor-pointer items-center gap-2 rounded-xl border border-border bg-card px-3 text-xs font-medium text-foreground-secondary hover:border-accent/40"
            >
              <input
                id={archivedToggleId}
                type="checkbox"
                checked={includeArchived}
                onChange={(event) => {
                  setIncludeArchived(event.target.checked);
                  setOffset(0);
                }}
                className="h-4 w-4 accent-[var(--vf-primary)]"
              />
              <span>Archived</span>
            </label>
          )}

          {hasActiveFilters && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={handleResetFilters}
              className="min-h-[44px]"
            >
              Reset
            </Button>
          )}
        </div>
      </div>

      {/* Load error state */}
      {loadErrorMessage && (
        <Alert variant="error" title="Could not load channels">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <span>{loadErrorMessage}</span>
            <Button
              type="button"
              variant="secondary"
              size="sm"
              onClick={() => void listQuery.refetch()}
              className="min-h-[40px]"
            >
              Try again
            </Button>
          </div>
        </Alert>
      )}

      {/* Loading skeleton grid */}
      {listQuery.isLoading ? (
        <div
          aria-busy="true"
          aria-label="Loading channels"
          className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3"
        >
          {[0, 1, 2].map((index) => (
            <Card key={index} className="space-y-4 p-5">
              <div className="flex items-center gap-3">
                <Skeleton className="h-10 w-10 rounded-xl" />
                <div className="flex-1 space-y-1.5">
                  <Skeleton className="h-4 w-32" />
                  <Skeleton className="h-3 w-20" />
                </div>
                <Skeleton className="h-5 w-16 rounded-full" />
              </div>
              <Skeleton className="h-8 w-full" />
              <Skeleton className="h-28 w-full rounded-xl" />
              <div className="flex justify-between pt-2">
                <Skeleton className="h-10 w-24 rounded-lg" />
                <Skeleton className="h-10 w-24 rounded-lg" />
              </div>
            </Card>
          ))}
        </div>
      ) : !loadErrorMessage && items.length === 0 ? (
        /* Empty states: truly 0 channels vs 0 matching filters */
        totalAllChannels === 0 ? (
          <Card className="p-6 text-center sm:p-10">
            <CardHeader className="items-center p-0">
              <div className="mb-3 inline-flex h-12 w-12 items-center justify-center rounded-2xl border border-accent/25 bg-accent-surface text-accent">
                <Tv className="h-6 w-6" aria-hidden="true" />
              </div>
              <CardTitle className="text-xl">Create your first channel</CardTitle>
              <CardDescription className="mx-auto mt-1.5 max-w-md text-sm leading-relaxed">
                Set up an independent editorial brand with its own audience, content niches, and
                short-form video style. Channels always start safely in Draft.
              </CardDescription>
            </CardHeader>
            <CardContent className="mt-6 flex justify-center p-0">
              <Link
                to={ROUTES.CHANNEL_NEW}
                className="inline-flex min-h-[44px] items-center justify-center gap-2 rounded-xl bg-primary px-5 text-sm font-semibold text-primary-foreground shadow-[var(--vf-shadow-sm)] transition-colors hover:bg-primary-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-background"
              >
                <Plus className="h-4 w-4" aria-hidden="true" />
                <span>Create Channel</span>
              </Link>
            </CardContent>
          </Card>
        ) : (
          <Card className="p-6 text-center sm:p-8">
            <p className="font-display text-base font-semibold text-foreground">
              No channels match your current filters
            </p>
            <p className="mt-1 text-xs text-foreground-secondary">
              Try clearing your search term, changing the status tab, or including archived
              channels.
            </p>
            <div className="mt-4 flex justify-center">
              <Button
                type="button"
                variant="secondary"
                size="sm"
                onClick={handleResetFilters}
                className="min-h-[44px]"
              >
                Reset filters
              </Button>
            </div>
          </Card>
        )
      ) : !loadErrorMessage ? (
        /* Populated responsive channel grid + server-side pagination */
        <div className="space-y-4">
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
            {items.map((channel) => (
              <ChannelCard
                key={channel.id}
                channel={channel}
                nicheCatalog={nicheCatalog}
                actionBusy={lifecycleMutation.isPending}
                onRequestLifecycleAction={handleRequestLifecycle}
              />
            ))}
          </div>

          {/* Server-side pagination footer */}
          <div className="flex flex-col items-center justify-between gap-3 rounded-2xl border border-border bg-card px-4 py-3 sm:flex-row">
            <p className="text-xs text-foreground-secondary">
              Showing <span className="font-semibold text-foreground">{currentPageStart}</span>–
              <span className="font-semibold text-foreground">{currentPageEnd}</span> of{" "}
              <span className="font-semibold text-foreground">{pagination.total}</span>{" "}
              {pagination.total === 1 ? "channel" : "channels"}
            </p>

            <div className="flex items-center gap-2">
              <Button
                type="button"
                variant="secondary"
                size="sm"
                disabled={!hasPreviousPage || listQuery.isFetching}
                onClick={() => setOffset(Math.max(0, pagination.offset - pagination.limit))}
                className="min-h-[44px]"
              >
                <ChevronLeft className="h-4 w-4" aria-hidden="true" />
                <span>Previous</span>
              </Button>
              <Button
                type="button"
                variant="secondary"
                size="sm"
                disabled={!hasNextPage || listQuery.isFetching}
                onClick={() => setOffset(pagination.offset + pagination.limit)}
                className="min-h-[44px]"
              >
                <span>Next</span>
                <ChevronRight className="h-4 w-4" aria-hidden="true" />
              </Button>
            </div>
          </div>
        </div>
      ) : null}

      <ChannelLifecycleDialog
        pending={pendingAction}
        isBusy={lifecycleMutation.isPending}
        onCancel={() => setPendingAction(null)}
        onConfirm={(reason) => void handleConfirmLifecycle(reason)}
      />
    </PageContainer>
  );
}
