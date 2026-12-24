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

  it("supports channel creation, general update, and settings get/patch with session CSRF", async () => {
    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      if (url === "/api/v1/auth/csrf") {
        return jsonResponse({ csrf_token: "wizard-csrf-token" });
      }
      if (url === "/api/v1/channels" && init?.method === "POST") {
        return jsonResponse(
          { id: "ch-new", slug: "fresh-draft", version: 1, status: "draft" },
          201,
        );
      }
      if (url === "/api/v1/channels/ch-new" && init?.method === "PATCH") {
        return jsonResponse(
          { detail: { code: "slug_already_exists", message: "Slug already exists." } },
          409,
        );
      }
      if (url === "/api/v1/channels/ch-new/settings" && init?.method === "GET") {
        return jsonResponse({ channel_id: "ch-new", language: "en", version: 1 });
      }
      if (url === "/api/v1/channels/ch-new/settings" && init?.method === "PATCH") {
        return jsonResponse({ channel_id: "ch-new", language: "es", version: 2 });
      }
      throw new Error(`Unexpected call: ${init?.method} ${url}`);
    });

    const client = new ApiClient({ baseUrl: "/api/v1", fetchImpl: fetchMock });
    const api = createChannelsApi(client);

    const created = await api.createChannel({
      display_name: "Fresh Draft",
      slug: "fresh-draft",
    });
    expect(created.id).toBe("ch-new");

    await expect(
      api.updateChannel("ch-new", { version: 1, slug: "duplicate-slug" }),
    ).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof ApiError && err.status === 409 && err.code === "slug_already_exists",
    );

    const settings = await api.getChannelSettings("ch-new");
    expect(settings.language).toBe("en");

    const updated = await api.updateChannelSettings("ch-new", {
      version: 1,
      language: "es",
    });
    expect(updated.version).toBe(2);

    const postCall = fetchMock.mock.calls.find(
      ([u, i]) => u === "/api/v1/channels" && i?.method === "POST",
    );
    expect((postCall?.[1]?.headers as Headers).get("X-CSRF-Token")).toBe("wizard-csrf-token");

    const patchSettingsCall = fetchMock.mock.calls.find(
      ([u, i]) => u === "/api/v1/channels/ch-new/settings" && i?.method === "PATCH",
    );
    expect((patchSettingsCall?.[1]?.headers as Headers).get("X-CSRF-Token")).toBe(
      "wizard-csrf-token",
    );
  });

  it("supports schedule PUT and destination list/create/patch/disconnect with session CSRF", async () => {
    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      if (url === "/api/v1/auth/csrf") {
        return jsonResponse({ csrf_token: "dest-csrf-token" });
      }
      if (url === "/api/v1/channels/ch-1/schedule" && init?.method === "PUT") {
        return jsonResponse({ channel_id: "ch-1", version: 3, slots: [] });
      }
      if (
        url === "/api/v1/channels/ch-1/destinations?include_disconnected=true" &&
        init?.method === "GET"
      ) {
        return jsonResponse({ items: [], total: 0 });
      }
      if (url === "/api/v1/channels/ch-1/destinations" && init?.method === "POST") {
        return jsonResponse(
          { id: "dest-yt", platform: "youtube", status: "pending", version: 1 },
          201,
        );
      }
      if (url === "/api/v1/channels/ch-1/destinations/dest-yt" && init?.method === "PATCH") {
        return jsonResponse({ id: "dest-yt", platform: "youtube", status: "disabled", version: 2 });
      }
      if (
        url === "/api/v1/channels/ch-1/destinations/dest-yt/disconnect" &&
        init?.method === "POST"
      ) {
        return jsonResponse({
          id: "dest-yt",
          platform: "youtube",
          status: "disconnected",
          provider_disconnect_performed: false,
          disconnect_scope: "local_configuration_only",
          version: 3,
        });
      }
      throw new Error(`Unexpected call: ${init?.method} ${url}`);
    });

    const client = new ApiClient({ baseUrl: "/api/v1", fetchImpl: fetchMock });
    const api = createChannelsApi(client);

    const sched = await api.replaceChannelSchedule("ch-1", {
      version: 2,
      slots: [{ day_of_week: 0, slot_time_local: "12:00", enabled: true }],
    });
    expect(sched.version).toBe(3);

    const listed = await api.listChannelDestinations("ch-1");
    expect(listed.total).toBe(0);

    const created = await api.createChannelDestination("ch-1", {
      platform: "youtube",
      display_name: "TwistLoop YouTube",
      daily_publish_limit: 2,
      platform_config: {
        schema_version: 1,
        default_privacy: "private",
        made_for_kids: false,
        allow_comments: true,
        notify_subscribers: true,
      },
    });
    expect(created.status).toBe("pending");

    const patched = await api.updateChannelDestination("ch-1", "dest-yt", {
      version: 1,
      status: "disabled",
    });
    expect(patched.status).toBe("disabled");

    const disconnected = await api.disconnectChannelDestination("ch-1", "dest-yt", {
      version: 2,
      reason: "Switching account",
    });
    expect(disconnected.disconnect_scope).toBe("local_configuration_only");
    expect(disconnected.provider_disconnect_performed).toBe(false);
  });
});
