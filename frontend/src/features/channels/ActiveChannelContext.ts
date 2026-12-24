import { createContext } from "react";

import type { ChannelListItem, ChannelListResponse, ChannelStatusCounts } from "@/types/channels";

export type NavigationGuardFn = () => boolean;

export interface ActiveChannelContextValue {
  /** Currently selected channel ID, or `null` for the "All Channels" workspace view. */
  readonly selectedChannelId: string | null;
  /** Resolved summary for the selected channel when loaded in the workspace directory. */
  readonly selectedChannel: ChannelListItem | null;
  /** All channels currently loaded for the selector (paginated up to server total). */
  readonly channels: readonly ChannelListItem[];
  /** Owner-scoped status counts across the entire workspace (from API `counts_by_status`). */
  readonly statusCounts: ChannelStatusCounts;
  /** Total channel count across all lifecycle states (including archived). */
  readonly totalChannelsCount: number;
  /** Whether more pages exist on the backend beyond the currently loaded selector slice. */
  readonly hasMoreChannels: boolean;
  readonly isLoading: boolean;
  readonly isLoadingMore: boolean;
  readonly isError: boolean;
  readonly errorMessage: string | null;
  /** Non-null notice when a previously selected channel became missing or inaccessible. */
  readonly selectionNotice: string | null;
  /** Raw initial page response for consumers reusing workspace channel counts. */
  readonly directoryData: ChannelListResponse | null;
  readonly selectChannel: (channelId: string | null) => void;
  readonly clearSelectionNotice: () => void;
  readonly loadMoreChannels: () => Promise<void>;
  /** Bounded server-side search across all pages when `hasMoreChannels` is true. */
  readonly searchChannels: (query: string, signal?: AbortSignal) => Promise<ChannelListItem[]>;
  readonly refreshChannels: () => Promise<void>;
  /** Register an unsaved-changes guard (e.g. from ChannelWizardPage). Returns unregister fn. */
  readonly registerUnsavedGuard: (guard: NavigationGuardFn) => () => void;
  /** Returns true if any registered view currently has unsaved edits. */
  readonly hasUnsavedChanges: () => boolean;
}

export const ActiveChannelContext = createContext<ActiveChannelContextValue | null>(null);
