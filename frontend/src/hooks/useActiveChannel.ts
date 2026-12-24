import { useContext } from "react";

import {
  ActiveChannelContext,
  type ActiveChannelContextValue,
} from "@/features/channels/ActiveChannelContext";

const FALLBACK_STATE: ActiveChannelContextValue = {
  selectedChannelId: null,
  selectedChannel: null,
  channels: [],
  statusCounts: { draft: 0, active: 0, paused: 0, archived: 0 },
  totalChannelsCount: 0,
  hasMoreChannels: false,
  isLoading: false,
  isLoadingMore: false,
  isError: false,
  errorMessage: null,
  selectionNotice: null,
  directoryData: null,
  selectChannel: () => undefined,
  clearSelectionNotice: () => undefined,
  loadMoreChannels: async () => undefined,
  searchChannels: async () => [],
  refreshChannels: async () => undefined,
  registerUnsavedGuard: () => () => undefined,
  hasUnsavedChanges: () => false,
};

/**
 * Access global active-channel selection and workspace channel directory.
 * Returns a safe read-only fallback when rendered outside `ActiveChannelProvider`
 * (e.g. isolated unit tests).
 */
export function useActiveChannel(): ActiveChannelContextValue {
  return useContext(ActiveChannelContext) ?? FALLBACK_STATE;
}
