import { describe, expect, it, vi } from "vitest";

import { ApiClient } from "@/services/apiClient";
import { ApiError } from "@/services/apiError";
import { createChannelsApi } from "@/services/channelsApi";

function jsonResponse(body: unknown, status = 200, headers?: Record<string, string>): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json",
      ...headers,
    },
  });
}

describe("channelsApi client", () => {
  it("serializes list filters cleanly and includes cookie credentials", async () => {
    const fetchMock = vi.fn<typeof fetch>(async () =>
      jsonResponse({
        items: [],
        pagination: { total: 0, limit: 12, offset: 12 },
        counts_by_status: { draft: 0, active: 0, paused: 0, archived: 0 },
      }),
    );

    const client = new ApiClient({
      baseUrl: "/api/v1",
      fetchImpl: fetchMock,
    });
    const api = createChannelsApi(client);

    await api.listChannels({
      status: "active",
      include_archived: false,
      niche: "comedy_memes",
      search: "twist",
      limit: 12,
      offset: 12,
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe(
      "/api/v1/channels?status=active&include_archived=false&niche=comedy_memes&search=twist&limit=12&offset=12",
    );
    expect(init?.method).toBe("GET");
    expect(init?.credentials).toBe("include");
    expect(init?.cache).toBe("no-store");
  });

  it("attaches session CSRF on lifecycle POST mutations and never retries 409 conflicts", async () => {
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url === "/api/v1/auth/csrf") {
        return jsonResponse({ csrf_token: "session-csrf-token" });
      }
      if (url === "/api/v1/channels/ch-1/archive") {
        return jsonResponse(
          {
            detail: {
              code: "version_conflict",
              message: "Channel was modified concurrently. Refresh and retry.",
            },
          },
          409,
        );
      }
      throw new Error(`Unexpected URL: ${url}`);
    });

    const client = new ApiClient({
      baseUrl: "/api/v1",
      fetchImpl: fetchMock,
    });
    const api = createChannelsApi(client);

    await expect(
      api.archiveChannel("ch-1", { version: 2, reason: "Seasonal break" }),
    ).rejects.toSatisfy((error: unknown) => {
      return error instanceof ApiError && error.status === 409 && error.code === "version_conflict";
    });

    // Exactly 1 CSRF fetch + 1 archive POST (never replayed automatically).
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const [, postInit] = fetchMock.mock.calls[1]!;
    expect(postInit?.method).toBe("POST");
    expect((postInit?.headers as Headers).get("X-CSRF-Token")).toBe("session-csrf-token");
    expect(JSON.parse(String(postInit?.body))).toEqual({
      version: 2,
      reason: "Seasonal break",
    });
  });

  it("parses Retry-After on 429 and channel_archived on 409", async () => {
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url === "/api/v1/auth/csrf") {
        return jsonResponse({ csrf_token: "csrf-2" });
      }
      if (url === "/api/v1/channels/ch-2/activate") {
        return jsonResponse(
          { detail: { code: "rate_limited", message: "Too many requests." } },
          429,
          { "Retry-After": "45" },
        );
      }
      return jsonResponse({ detail: { code: "channel_archived", message: "Archived." } }, 409);
    });

    const client = new ApiClient({ baseUrl: "/api/v1", fetchImpl: fetchMock });
    const api = createChannelsApi(client);

    await expect(api.activateChannel("ch-2", { version: 1 })).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof ApiError &&
        err.status === 429 &&
        err.code === "rate_limited" &&
        err.retryAfterSeconds === 45,
    );

    await expect(api.pauseChannel("ch-2", { version: 1 })).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof ApiError && err.status === 409 && err.code === "channel_archived",
    );
  });
});
