import { apiClient, type ApiClient } from "@/services/apiClient";
import type {
  ChannelDestinationListResponse,
  ChannelDestinationResponse,
  ChannelDetail,
  ChannelLifecycleAction,
  ChannelLifecycleActionRequest,
  ChannelListParams,
  ChannelListResponse,
  ChannelScheduleResponse,
  ChannelSettingsResponse,
  CreateChannelDestinationRequest,
  CreateChannelRequest,
  DestinationDisconnectResponse,
  DisconnectChannelDestinationRequest,
  NicheCatalogResponse,
  ReplaceChannelScheduleRequest,
  UpdateChannelDestinationRequest,
  UpdateChannelRequest,
  UpdateChannelSettingsRequest,
} from "@/types/channels";

export interface ChannelsApiClient {
  listChannels: (params?: ChannelListParams, signal?: AbortSignal) => Promise<ChannelListResponse>;
  getChannel: (channelId: string, signal?: AbortSignal) => Promise<ChannelDetail>;
  createChannel: (payload: CreateChannelRequest, signal?: AbortSignal) => Promise<ChannelDetail>;
  updateChannel: (
    channelId: string,
    payload: UpdateChannelRequest,
    signal?: AbortSignal,
  ) => Promise<ChannelDetail>;
  getChannelSettings: (channelId: string, signal?: AbortSignal) => Promise<ChannelSettingsResponse>;
  updateChannelSettings: (
    channelId: string,
    payload: UpdateChannelSettingsRequest,
    signal?: AbortSignal,
  ) => Promise<ChannelSettingsResponse>;
  getChannelSchedule: (channelId: string, signal?: AbortSignal) => Promise<ChannelScheduleResponse>;
  replaceChannelSchedule: (
    channelId: string,
    payload: ReplaceChannelScheduleRequest,
    signal?: AbortSignal,
  ) => Promise<ChannelScheduleResponse>;
  listChannelDestinations: (
    channelId: string,
    includeDisconnected?: boolean,
    signal?: AbortSignal,
  ) => Promise<ChannelDestinationListResponse>;
  createChannelDestination: (
    channelId: string,
    payload: CreateChannelDestinationRequest,
    signal?: AbortSignal,
  ) => Promise<ChannelDestinationResponse>;
  updateChannelDestination: (
    channelId: string,
    destinationId: string,
    payload: UpdateChannelDestinationRequest,
    signal?: AbortSignal,
  ) => Promise<ChannelDestinationResponse>;
  disconnectChannelDestination: (
    channelId: string,
    destinationId: string,
    payload: DisconnectChannelDestinationRequest,
    signal?: AbortSignal,
  ) => Promise<DestinationDisconnectResponse>;
  getNicheCatalog: (signal?: AbortSignal) => Promise<NicheCatalogResponse>;
  activateChannel: (
    channelId: string,
    payload: ChannelLifecycleActionRequest,
    signal?: AbortSignal,
  ) => Promise<ChannelDetail>;
  pauseChannel: (
    channelId: string,
    payload: ChannelLifecycleActionRequest,
    signal?: AbortSignal,
  ) => Promise<ChannelDetail>;
  resumeChannel: (
    channelId: string,
    payload: ChannelLifecycleActionRequest,
    signal?: AbortSignal,
  ) => Promise<ChannelDetail>;
  archiveChannel: (
    channelId: string,
    payload: ChannelLifecycleActionRequest,
    signal?: AbortSignal,
  ) => Promise<ChannelDetail>;
  reactivateChannel: (
    channelId: string,
    payload: ChannelLifecycleActionRequest,
    signal?: AbortSignal,
  ) => Promise<ChannelDetail>;
  runLifecycleAction: (
    channelId: string,
    action: ChannelLifecycleAction,
    payload: ChannelLifecycleActionRequest,
    signal?: AbortSignal,
  ) => Promise<ChannelDetail>;
}

function encodeSegment(segment: string): string {
  return encodeURIComponent(segment);
}

function buildChannelsListQuery(params?: ChannelListParams): string {
  if (!params) {
    return "";
  }

  const searchParams = new URLSearchParams();
  if (params.status) {
    searchParams.set("status", params.status);
  }
  if (params.include_archived !== undefined) {
    searchParams.set("include_archived", params.include_archived ? "true" : "false");
  }
  if (params.niche && params.niche.trim() !== "") {
    searchParams.set("niche", params.niche.trim());
  }
  if (params.search && params.search.trim() !== "") {
    searchParams.set("search", params.search.trim());
  }
  if (params.limit !== undefined) {
    searchParams.set("limit", String(params.limit));
  }
  if (params.offset !== undefined && params.offset > 0) {
    searchParams.set("offset", String(params.offset));
  }

  const serialized = searchParams.toString();
  return serialized ? `?${serialized}` : "";
}

function buildLifecycleBody(payload: ChannelLifecycleActionRequest): ChannelLifecycleActionRequest {
  const trimmedReason = payload.reason?.trim();
  return trimmedReason
    ? { version: payload.version, reason: trimmedReason }
    : { version: payload.version };
}

/**
 * Typed client for `/api/v1/channels` reusing the shared same-origin cookie +
 * session-bound CSRF ApiClient without caching private data in browser storage.
 */
export function createChannelsApi(client: ApiClient = apiClient): ChannelsApiClient {
  function runLifecycleAction(
    channelId: string,
    action: ChannelLifecycleAction,
    payload: ChannelLifecycleActionRequest,
    signal?: AbortSignal,
  ): Promise<ChannelDetail> {
    return client.request<ChannelDetail>(`/channels/${encodeSegment(channelId)}/${action}`, {
      method: "POST",
      body: buildLifecycleBody(payload),
      csrfScope: "session",
      signal,
    });
  }

  return {
    listChannels(params, signal) {
      return client.request<ChannelListResponse>(`/channels${buildChannelsListQuery(params)}`, {
        method: "GET",
        signal,
      });
    },

    getChannel(channelId, signal) {
      return client.request<ChannelDetail>(`/channels/${encodeSegment(channelId)}`, {
        method: "GET",
        signal,
      });
    },

    createChannel(payload, signal) {
      return client.request<ChannelDetail>("/channels", {
        method: "POST",
        body: payload,
        csrfScope: "session",
        signal,
      });
    },

    updateChannel(channelId, payload, signal) {
      return client.request<ChannelDetail>(`/channels/${encodeSegment(channelId)}`, {
        method: "PATCH",
        body: payload,
        csrfScope: "session",
        signal,
      });
    },

    getChannelSettings(channelId, signal) {
      return client.request<ChannelSettingsResponse>(
        `/channels/${encodeSegment(channelId)}/settings`,
        {
          method: "GET",
          signal,
        },
      );
    },

    updateChannelSettings(channelId, payload, signal) {
      return client.request<ChannelSettingsResponse>(
        `/channels/${encodeSegment(channelId)}/settings`,
        {
          method: "PATCH",
          body: payload,
          csrfScope: "session",
          signal,
        },
      );
    },

    getChannelSchedule(channelId, signal) {
      return client.request<ChannelScheduleResponse>(
        `/channels/${encodeSegment(channelId)}/schedule`,
        {
          method: "GET",
          signal,
        },
      );
    },

    replaceChannelSchedule(channelId, payload, signal) {
      return client.request<ChannelScheduleResponse>(
        `/channels/${encodeSegment(channelId)}/schedule`,
        {
          method: "PUT",
          body: payload,
          csrfScope: "session",
          signal,
        },
      );
    },

    listChannelDestinations(channelId, includeDisconnected = true, signal) {
      const qs = includeDisconnected ? "?include_disconnected=true" : "?include_disconnected=false";
      return client.request<ChannelDestinationListResponse>(
        `/channels/${encodeSegment(channelId)}/destinations${qs}`,
        {
          method: "GET",
          signal,
        },
      );
    },

    createChannelDestination(channelId, payload, signal) {
      return client.request<ChannelDestinationResponse>(
        `/channels/${encodeSegment(channelId)}/destinations`,
        {
          method: "POST",
          body: payload,
          csrfScope: "session",
          signal,
        },
      );
    },

    updateChannelDestination(channelId, destinationId, payload, signal) {
      return client.request<ChannelDestinationResponse>(
        `/channels/${encodeSegment(channelId)}/destinations/${encodeSegment(destinationId)}`,
        {
          method: "PATCH",
          body: payload,
          csrfScope: "session",
          signal,
        },
      );
    },

    disconnectChannelDestination(channelId, destinationId, payload, signal) {
      const trimmedReason = payload.reason?.trim();
      const body = trimmedReason
        ? { version: payload.version, reason: trimmedReason }
        : { version: payload.version };
      return client.request<DestinationDisconnectResponse>(
        `/channels/${encodeSegment(channelId)}/destinations/${encodeSegment(destinationId)}/disconnect`,
        {
          method: "POST",
          body,
          csrfScope: "session",
          signal,
        },
      );
    },

    getNicheCatalog(signal) {
      return client.request<NicheCatalogResponse>("/channels/metadata/niches", {
        method: "GET",
        signal,
      });
    },

    activateChannel(channelId, payload, signal) {
      return runLifecycleAction(channelId, "activate", payload, signal);
    },

    pauseChannel(channelId, payload, signal) {
      return runLifecycleAction(channelId, "pause", payload, signal);
    },

    resumeChannel(channelId, payload, signal) {
      return runLifecycleAction(channelId, "resume", payload, signal);
    },

    archiveChannel(channelId, payload, signal) {
      return runLifecycleAction(channelId, "archive", payload, signal);
    },

    reactivateChannel(channelId, payload, signal) {
      return runLifecycleAction(channelId, "reactivate", payload, signal);
    },

    runLifecycleAction,
  };
}

export const channelsApi = createChannelsApi();
