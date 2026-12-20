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
