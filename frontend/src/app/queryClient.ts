import { QueryClient } from "@tanstack/react-query";

export const AUTH_QUERY_KEYS = {
  all: ["auth"] as const,
  me: ["auth", "me"] as const,
  session: ["auth", "session"] as const,
  sessions: ["auth", "sessions"] as const,
};

export const HEALTH_QUERY_KEYS = {
  all: ["system-health"] as const,
  snapshot: ["system-health", "snapshot"] as const,
};

export const CHANNELS_QUERY_KEYS = {
  all: ["channels"] as const,
  niches: ["channels", "niches"] as const,
  lists: () => ["channels", "list"] as const,
  list: (params: Record<string, unknown>) => ["channels", "list", params] as const,
  details: () => ["channels", "detail"] as const,
  detail: (channelId: string) => ["channels", "detail", channelId] as const,
  settings: (channelId: string) => ["channels", "settings", channelId] as const,
  schedule: (channelId: string) => ["channels", "schedule", channelId] as const,
  destinations: (channelId: string) => ["channels", "destinations", channelId] as const,
};

export const JOBS_QUERY_KEYS = {
  all: ["jobs"] as const,
  lists: () => ["jobs", "list"] as const,
  list: (params: Record<string, unknown>) => ["jobs", "list", params] as const,
  summaries: () => ["jobs", "summary"] as const,
  summary: (channelId: string | null) => ["jobs", "summary", channelId] as const,
  details: () => ["jobs", "detail"] as const,
  detail: (jobId: string) => ["jobs", "detail", jobId] as const,
};

/**
 * Create a conservative TanStack Query client aligned with ViralFlow security rules:
 * - Never automatically retries failed mutations (prevents duplicate POST/DELETE replays).
 * - Disables automatic background query retries to avoid hammering rate-limited auth endpoints.
 * - Disables automatic window-focus refetching so AuthProvider exclusively controls
 *   non-extending GET /auth/session revalidation.
 */
export function createAppQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        refetchOnWindowFocus: false,
        refetchOnReconnect: false,
        staleTime: 0,
        gcTime: 5 * 60 * 1000,
      },
      mutations: {
        retry: false,
      },
    },
  });
}
