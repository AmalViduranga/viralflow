import { useQuery, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useCallback, useMemo, useRef, useState } from "react";
import { useLocation } from "react-router";

import { CHANNELS_QUERY_KEYS } from "@/app/queryClient";
import {
  ActiveChannelContext,
  type ActiveChannelContextValue,
  type NavigationGuardFn,
} from "@/features/channels/ActiveChannelContext";
import { formatChannelMutationError } from "@/features/channels/channelFormatters";
import { useAuth } from "@/hooks/useAuth";
import { isApiError, isAuthFailureError } from "@/services/apiError";
import { channelsApi as defaultChannelsApi, type ChannelsApiClient } from "@/services/channelsApi";
import type { ChannelListItem, ChannelStatusCounts } from "@/types/channels";

const SELECTOR_PAGE_LIMIT = 50;

const EMPTY_COUNTS: ChannelStatusCounts = {
  draft: 0,
  active: 0,
  paused: 0,
  archived: 0,
};

function extractRouteChannelId(pathname: string): string | null {
  const match = /^\/channels\/([^/]+)(?:\/edit)?\/?$/.exec(pathname);
  if (!match || !match[1] || match[1] === "new") {
    return null;
  }
  return decodeURIComponent(match[1]);
}

export interface ActiveChannelProviderProps {
  readonly children: ReactNode;
  readonly api?: ChannelsApiClient;
  readonly pageLimit?: number;
}

function ActiveChannelStateBoundary({
  children,
  api,
  pageLimit,
  isAuthenticated,
}: {
  readonly children: ReactNode;
  readonly api: ChannelsApiClient;
  readonly pageLimit: number;
  readonly isAuthenticated: boolean;
}) {
  const { handleUnauthorized } = useAuth();
  const { pathname } = useLocation();
  const queryClient = useQueryClient();

  const [selectedChannelId, setSelectedChannelId] = useState<string | null>(null);
  const [extraPages, setExtraPages] = useState<ChannelListItem[]>([]);
  const [isLoadingMore, setIsLoadingMore] = useState(false);
  const [selectionNotice, setSelectionNotice] = useState<string | null>(null);

  const unsavedGuardsRef = useRef<Set<NavigationGuardFn>>(new Set());
  const loadMoreReqIdRef = useRef(0);

  const directoryQuery = useQuery({
    // Placed under CHANNELS_QUERY_KEYS.lists() so all channel mutations automatically refresh selector & Overview.
    queryKey: CHANNELS_QUERY_KEYS.list({
      scope: "global-selector",
      include_archived: true,
      limit: pageLimit,
      offset: 0,
    }),
    enabled: isAuthenticated,
    queryFn: async ({ signal }) => {
      try {
        return await api.listChannels(
          {
            include_archived: true,
            limit: pageLimit,
            offset: 0,
          },
          signal,
        );
      } catch (error) {
        if (isApiError(error) && isAuthFailureError(error)) {
          handleUnauthorized(error);
        }
        throw error;
      }
    },
    staleTime: 30_000,
  });

  // Synchronize selected channel with `/channels/:channelId` and `/channels/:channelId/edit` routes.
  const routeChannelId = extractRouteChannelId(pathname);
  const effectiveSelectedId = routeChannelId ?? selectedChannelId;

  const channels = useMemo(() => {
    const firstPage = directoryQuery.data?.items ?? [];
    if (extraPages.length === 0) {
      return firstPage;
    }
    const seen = new Set(firstPage.map((c) => c.id));
    const merged = [...firstPage];
    for (const item of extraPages) {
      if (!seen.has(item.id)) {
        seen.add(item.id);
        merged.push(item);
      }
    }
    return merged;
  }, [directoryQuery.data?.items, extraPages]);

  const statusCounts = directoryQuery.data?.counts_by_status ?? EMPTY_COUNTS;
  const totalChannelsCount =
    statusCounts.active + statusCounts.draft + statusCounts.paused + statusCounts.archived;
  const serverTotal = directoryQuery.data?.pagination.total ?? 0;
  const hasMoreChannels = channels.length < serverTotal;

  // Resolve selected channel and fall back safely if a previously chosen channel disappeared.
  const matchedChannel = useMemo(
    () =>
      effectiveSelectedId ? (channels.find((c) => c.id === effectiveSelectedId) ?? null) : null,
    [channels, effectiveSelectedId],
  );

  const selectionMissing =
    Boolean(selectedChannelId) &&
    !routeChannelId &&
    directoryQuery.isSuccess &&
    !hasMoreChannels &&
    !channels.some((c) => c.id === selectedChannelId);

  const safeSelectedId = selectionMissing ? null : effectiveSelectedId;
  const safeSelectedChannel = selectionMissing ? null : matchedChannel;
  const effectiveSelectionNotice = selectionMissing
    ? "The previously selected channel is no longer available. Showing All Channels."
    : selectionNotice;

  const selectChannel = useCallback((channelId: string | null) => {
    setSelectionNotice(null);
    setSelectedChannelId(channelId);
  }, []);

  const clearSelectionNotice = useCallback(() => {
    setSelectionNotice(null);
    if (selectionMissing) {
      setSelectedChannelId(null);
    }
  }, [selectionMissing]);

  const loadMoreChannels = useCallback(async () => {
    if (!isAuthenticated || isLoadingMore || !hasMoreChannels) return;
    const reqId = ++loadMoreReqIdRef.current;
    setIsLoadingMore(true);
    try {
      const nextPage = await api.listChannels({
        include_archived: true,
        limit: pageLimit,
        offset: channels.length,
      });
      if (reqId !== loadMoreReqIdRef.current) return;
      setExtraPages((prev) => [...prev, ...nextPage.items]);
    } catch (error) {
      if (isApiError(error) && isAuthFailureError(error)) {
        handleUnauthorized(error);
      }
    } finally {
      if (reqId === loadMoreReqIdRef.current) {
        setIsLoadingMore(false);
      }
    }
  }, [
    api,
    channels.length,
    handleUnauthorized,
    hasMoreChannels,
    isAuthenticated,
    isLoadingMore,
    pageLimit,
  ]);

  const searchChannels = useCallback(
    async (query: string, signal?: AbortSignal): Promise<ChannelListItem[]> => {
      if (!isAuthenticated) return [];
      const trimmed = query.trim();
      if (!trimmed) return [];
      try {
        const res = await api.listChannels(
          {
            include_archived: true,
            search: trimmed,
            limit: pageLimit,
            offset: 0,
          },
          signal,
        );
        return res.items;
      } catch (error) {
        if (isApiError(error) && isAuthFailureError(error)) {
          handleUnauthorized(error);
        }
        throw error;
      }
    },
    [api, handleUnauthorized, isAuthenticated, pageLimit],
  );

  const refreshChannels = useCallback(async () => {
    setExtraPages([]);
    await queryClient.invalidateQueries({ queryKey: CHANNELS_QUERY_KEYS.lists() });
  }, [queryClient]);

  const registerUnsavedGuard = useCallback((guard: NavigationGuardFn) => {
    unsavedGuardsRef.current.add(guard);
    return () => {
      unsavedGuardsRef.current.delete(guard);
    };
  }, []);

  const hasUnsavedChanges = useCallback(() => {
    for (const guard of unsavedGuardsRef.current) {
      if (guard()) return true;
    }
    return false;
  }, []);

  const value = useMemo<ActiveChannelContextValue>(
    () => ({
      selectedChannelId: safeSelectedId,
      selectedChannel: safeSelectedChannel,
      channels,
      statusCounts,
      totalChannelsCount,
      hasMoreChannels,
      isLoading: directoryQuery.isLoading,
      isLoadingMore,
      isError: directoryQuery.isError && !isAuthFailureError(directoryQuery.error),
      errorMessage: directoryQuery.isError
        ? formatChannelMutationError(directoryQuery.error)
        : null,
      selectionNotice: effectiveSelectionNotice,
      directoryData: directoryQuery.data ?? null,
      selectChannel,
      clearSelectionNotice,
      loadMoreChannels,
      searchChannels,
      refreshChannels,
      registerUnsavedGuard,
      hasUnsavedChanges,
    }),
    [
      channels,
      clearSelectionNotice,
      directoryQuery.data,
      directoryQuery.error,
      directoryQuery.isError,
      directoryQuery.isLoading,
      effectiveSelectionNotice,
      hasMoreChannels,
      hasUnsavedChanges,
      isLoadingMore,
      loadMoreChannels,
      searchChannels,
      refreshChannels,
      registerUnsavedGuard,
      safeSelectedChannel,
      safeSelectedId,
      selectChannel,
      statusCounts,
      totalChannelsCount,
    ],
  );

  return <ActiveChannelContext.Provider value={value}>{children}</ActiveChannelContext.Provider>;
}

/**
 * Provides owner-scoped global channel selection and directory state strictly in memory.
 * Keyed by authentication state so logout or session expiry resets all selection state immediately.
 */
export function ActiveChannelProvider({
  children,
  api = defaultChannelsApi,
  pageLimit = SELECTOR_PAGE_LIMIT,
}: ActiveChannelProviderProps) {
  const { status: authStatus, user } = useAuth();
  const isAuthenticated = authStatus === "authenticated";
  const boundaryKey = isAuthenticated ? `auth:${user?.id ?? "admin"}` : "unauthenticated";

  return (
    <ActiveChannelStateBoundary
      key={boundaryKey}
      api={api}
      pageLimit={pageLimit}
      isAuthenticated={isAuthenticated}
    >
      {children}
    </ActiveChannelStateBoundary>
  );
}
