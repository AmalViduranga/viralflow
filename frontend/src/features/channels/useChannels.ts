import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { CHANNELS_QUERY_KEYS } from "@/app/queryClient";
import { useAuth } from "@/hooks/useAuth";
import { isApiError, isAuthFailureError } from "@/services/apiError";
import { channelsApi as defaultChannelsApi, type ChannelsApiClient } from "@/services/channelsApi";
import type { ChannelDetail, ChannelLifecycleAction, ChannelListParams } from "@/types/channels";

export interface ChannelLifecycleMutationVariables {
  readonly channelId: string;
  readonly action: ChannelLifecycleAction;
  readonly version: number;
  readonly reason?: string;
}

export function useChannelsList(
  params: ChannelListParams,
  api: ChannelsApiClient = defaultChannelsApi,
) {
  const { handleUnauthorized } = useAuth();
  const queryKeyParams: Record<string, unknown> = {
    status: params.status ?? null,
    include_archived: params.include_archived ?? false,
    niche: params.niche ?? null,
    search: params.search ?? null,
    limit: params.limit ?? 12,
    offset: params.offset ?? 0,
  };

  return useQuery({
    queryKey: CHANNELS_QUERY_KEYS.list(queryKeyParams),
    queryFn: async ({ signal }) => {
      try {
        return await api.listChannels(params, signal);
      } catch (error) {
        if (isApiError(error) && isAuthFailureError(error)) {
          handleUnauthorized(error);
        }
        throw error;
      }
    },
    staleTime: 0,
  });
}

export function useNicheCatalog(api: ChannelsApiClient = defaultChannelsApi) {
  const { handleUnauthorized } = useAuth();

  return useQuery({
    queryKey: CHANNELS_QUERY_KEYS.niches,
    queryFn: async ({ signal }) => {
      try {
        return await api.getNicheCatalog(signal);
      } catch (error) {
        if (isApiError(error) && isAuthFailureError(error)) {
          handleUnauthorized(error);
        }
        throw error;
      }
    },
    staleTime: 10 * 60 * 1000,
  });
}

export function useChannelDetail(
  channelId: string | undefined,
  api: ChannelsApiClient = defaultChannelsApi,
) {
  const { handleUnauthorized } = useAuth();

  return useQuery({
    queryKey: CHANNELS_QUERY_KEYS.detail(channelId ?? ""),
    enabled: Boolean(channelId),
    queryFn: async ({ signal }) => {
      try {
        return await api.getChannel(channelId!, signal);
      } catch (error) {
        if (isApiError(error) && isAuthFailureError(error)) {
          handleUnauthorized(error);
        }
        throw error;
      }
    },
    staleTime: 0,
  });
}

export function useChannelSchedulePreview(
  channelId: string | undefined,
  enabled: boolean,
  api: ChannelsApiClient = defaultChannelsApi,
) {
  const { handleUnauthorized } = useAuth();

  return useQuery({
    queryKey: CHANNELS_QUERY_KEYS.schedule(channelId ?? ""),
    enabled: Boolean(channelId) && enabled,
    queryFn: async ({ signal }) => {
      try {
        return await api.getChannelSchedule(channelId!, signal);
      } catch (error) {
        if (isApiError(error) && isAuthFailureError(error)) {
          handleUnauthorized(error);
        }
        throw error;
      }
    },
    staleTime: 0,
  });
}

export function useChannelLifecycleMutation(api: ChannelsApiClient = defaultChannelsApi) {
  const queryClient = useQueryClient();
  const { handleUnauthorized } = useAuth();

  return useMutation<ChannelDetail, unknown, ChannelLifecycleMutationVariables>({
    retry: false,
    mutationFn: async ({ channelId, action, version, reason }) => {
      return api.runLifecycleAction(channelId, action, { version, reason });
    },
    onSuccess: async (updatedChannel) => {
      queryClient.setQueryData(CHANNELS_QUERY_KEYS.detail(updatedChannel.id), updatedChannel);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: CHANNELS_QUERY_KEYS.lists() }),
        queryClient.invalidateQueries({
          queryKey: CHANNELS_QUERY_KEYS.schedule(updatedChannel.id),
        }),
      ]);
    },
    onError: async (error, variables) => {
      if (isApiError(error) && isAuthFailureError(error)) {
        handleUnauthorized(error);
        return;
      }
      if (isApiError(error) && (error.status === 409 || error.status === 404)) {
        await Promise.all([
          queryClient.invalidateQueries({ queryKey: CHANNELS_QUERY_KEYS.lists() }),
          queryClient.invalidateQueries({
            queryKey: CHANNELS_QUERY_KEYS.detail(variables.channelId),
          }),
          queryClient.invalidateQueries({
            queryKey: CHANNELS_QUERY_KEYS.schedule(variables.channelId),
          }),
        ]);
      }
    },
  });
}
