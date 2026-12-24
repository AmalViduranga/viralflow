import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  BACKGROUND_POLL_HEADER_NAME,
  CSRF_HEADER_NAME,
  createApiClient,
} from "@/services/apiClient";
import { ApiError, parseRetryAfterSeconds } from "@/services/apiError";
import { createAuthApi } from "@/services/authApi";

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json",
      ...headers,
    },
  });
}

describe("ApiClient and CSRF lifecycle", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
  });

  it("uses same-origin /api/v1 with credentials: include and cache: no-store by default", async () => {
    const fetchMock = vi.fn<typeof fetch>(async () =>
      jsonResponse({
        id: "00000000-0000-0000-0000-000000000001",
        email: "admin@example.invalid",
        is_active: true,
        mfa_enabled: true,
        remaining_recovery_codes: 10,
        last_login_at: null,
      }),
    );

    const client = createApiClient({ baseUrl: "/api/v1", fetchImpl: fetchMock });
    const authApi = createAuthApi(client);

    const me = await authApi.getMe();
    expect(me.email).toBe("admin@example.invalid");

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("/api/v1/auth/me");
    expect(init?.credentials).toBe("include");
    expect(init?.cache).toBe("no-store");
    expect(init?.method).toBe("GET");
  });

  it("blocks cross-origin authentication URLs before sending any network request", async () => {
    const fetchMock = vi.fn<typeof fetch>();
    const client = createApiClient({
      baseUrl: "https://other-origin.invalid/api/v1",
      fetchImpl: fetchMock,
      getCurrentOrigin: () => "https://studio.viralflow.invalid",
    });

    await expect(client.request("/auth/me")).rejects.toMatchObject({
      code: "cross_origin_blocked",
      status: 0,
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("acquires CSRF token in memory, attaches X-CSRF-Token, deduplicates concurrent requests, and never writes to browser storage", async () => {
    let csrfCalls = 0;
    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      if (url === "/api/v1/auth/csrf") {
        csrfCalls += 1;
        await Promise.resolve();
        return jsonResponse({ csrf_token: "synthetic-session-csrf-token" });
      }
      if (url.startsWith("/api/v1/auth/sessions/")) {
        const headers = new Headers(init?.headers);
        expect(headers.get(CSRF_HEADER_NAME)).toBe("synthetic-session-csrf-token");
        return new Response(null, { status: 204 });
      }
      throw new Error(`Unexpected URL: ${url}`);
    });

    const client = createApiClient({ baseUrl: "/api/v1", fetchImpl: fetchMock });
    const authApi = createAuthApi(client);

    await Promise.all([
      authApi.revokeSession("session-1"),
      authApi.revokeSession("session-2"),
      authApi.revokeSession("session-3"),
    ]);

    expect(csrfCalls).toBe(1);
    expect(client.hasCachedCsrf("session")).toBe(true);
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("invalidates stale CSRF token on 403 csrf_failed without replaying the failed mutation", async () => {
    let csrfFetchCount = 0;
    let logoutCalls = 0;

    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      if (url === "/api/v1/auth/csrf") {
        csrfFetchCount += 1;
        return jsonResponse({ csrf_token: `synthetic-token-${csrfFetchCount}` });
      }
      if (url === "/api/v1/auth/logout") {
        logoutCalls += 1;
        const headers = new Headers(init?.headers);
        if (logoutCalls === 1) {
          expect(headers.get(CSRF_HEADER_NAME)).toBe("synthetic-token-1");
          return jsonResponse(
            { detail: { code: "csrf_failed", message: "CSRF verification failed." } },
            403,
          );
        }
        expect(headers.get(CSRF_HEADER_NAME)).toBe("synthetic-token-2");
        return new Response(null, { status: 204 });
      }
      throw new Error(`Unexpected URL: ${url}`);
    });

    const client = createApiClient({ baseUrl: "/api/v1", fetchImpl: fetchMock });
    const authApi = createAuthApi(client);

    // First attempt fails with 403 csrf_failed and must NOT automatically replay POST /logout.
    await expect(authApi.logout()).rejects.toMatchObject({
      status: 403,
      code: "csrf_failed",
    });
    expect(logoutCalls).toBe(1);
    expect(csrfFetchCount).toBe(1);
    expect(client.hasCachedCsrf()).toBe(false);

    // A subsequent explicit user action acquires a fresh token and succeeds.
    await authApi.logout();
    expect(logoutCalls).toBe(2);
    expect(csrfFetchCount).toBe(2);
    expect(client.hasCachedCsrf()).toBe(false);
  });

  it("invalidates pre-auth CSRF token after MFA promotion and session CSRF token after password change", async () => {
    let csrfFetchCount = 0;
    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      if (url === "/api/v1/auth/csrf") {
        csrfFetchCount += 1;
        return jsonResponse({ csrf_token: `token-v${csrfFetchCount}` });
      }
      if (url === "/api/v1/auth/mfa/verify") {
        expect(new Headers(init?.headers).get(CSRF_HEADER_NAME)).toBe("token-v1");
        return jsonResponse({
          status: "authenticated",
          session: {
            id: "s1",
            device_label: "Chrome",
            idle_expires_at: "2026-12-20T20:00:00Z",
            absolute_expires_at: "2026-12-21T19:00:00Z",
          },
        });
      }
      if (url === "/api/v1/auth/password/change") {
        expect(new Headers(init?.headers).get(CSRF_HEADER_NAME)).toBe("token-v2");
        return jsonResponse({ status: "password_changed", other_sessions_revoked: true });
      }
      throw new Error(`Unexpected URL: ${url}`);
    });

    const client = createApiClient({ baseUrl: "/api/v1", fetchImpl: fetchMock });
    const authApi = createAuthApi(client);

    await authApi.verifyMfaCode({ code: "123456" });
    expect(client.hasCachedCsrf()).toBe(false);

    await authApi.changePassword({
      current_password: "synthetic-current-password",
      new_password: "synthetic-new-strong-password",
      totp_code: "654321",
    });
    expect(csrfFetchCount).toBe(2);
    expect(client.hasCachedCsrf()).toBe(false);
  });

  it("parses 401, 403, 404, 422, 429 with Retry-After, 500, and 503 into sanitized ApiErrors", async () => {
    const scenarios: Array<{
      response: Response;
      expectedStatus: number;
      expectedCode: string;
      expectedRetryAfter?: number | null;
    }> = [
      {
        response: jsonResponse(
          { detail: { code: "session_expired", message: "Session has expired." } },
          401,
        ),
        expectedStatus: 401,
        expectedCode: "session_expired",
      },
      {
        response: jsonResponse(
          { detail: { code: "origin_not_allowed", message: "Request origin is not allowed." } },
          403,
        ),
        expectedStatus: 403,
        expectedCode: "origin_not_allowed",
      },
      {
        response: jsonResponse(
          { detail: { code: "session_not_found", message: "Session not found." } },
          404,
        ),
        expectedStatus: 404,
        expectedCode: "session_not_found",
      },
      {
        response: jsonResponse(
          {
            detail: [
              {
                loc: ["body", "password"],
                msg: "String should have at least 1 character",
                type: "string_too_short",
                input: "super-secret-should-never-leak",
              },
            ],
          },
          422,
        ),
        expectedStatus: 422,
        expectedCode: "validation_error",
      },
      {
        response: jsonResponse(
          {
            detail: {
              code: "rate_limited",
              message: "Too many authentication requests. Try again later.",
            },
          },
          429,
          { "Retry-After": "45" },
        ),
        expectedStatus: 429,
        expectedCode: "rate_limited",
        expectedRetryAfter: 45,
      },
      {
        response: new Response("Internal stack trace secret", { status: 500 }),
        expectedStatus: 500,
        expectedCode: "http_error",
      },
      {
        response: jsonResponse(
          {
            detail: {
              code: "auth_unavailable",
              message: "Authentication service is temporarily unavailable.",
            },
          },
          503,
        ),
        expectedStatus: 503,
        expectedCode: "auth_unavailable",
      },
    ];

    for (const scenario of scenarios) {
      const fetchMock = vi.fn<typeof fetch>(async () => scenario.response);
      const client = createApiClient({ baseUrl: "/api/v1", fetchImpl: fetchMock });

      let caught: unknown;
      try {
        await client.request("/auth/me");
      } catch (err) {
        caught = err;
      }

      expect(caught).toBeInstanceOf(ApiError);
      const apiErr = caught as ApiError;
      expect(apiErr.status).toBe(scenario.expectedStatus);
      expect(apiErr.code).toBe(scenario.expectedCode);
      if (scenario.expectedRetryAfter !== undefined) {
        expect(apiErr.retryAfterSeconds).toBe(scenario.expectedRetryAfter);
      }
      // Verify sensitive input and raw 500 stack text are never leaked.
      expect(JSON.stringify(apiErr.toJSON())).not.toContain("super-secret-should-never-leak");
      expect(apiErr.message).not.toContain("Internal stack trace secret");
    }
  });

  it("parses both numeric and HTTP-date Retry-After headers", () => {
    const baseNow = Date.UTC(2026, 11, 20, 12, 0, 0);
    expect(parseRetryAfterSeconds("120", baseNow)).toBe(120);
    expect(parseRetryAfterSeconds("0", baseNow)).toBe(0);
    expect(parseRetryAfterSeconds("Sun, 20 Dec 2026 12:01:30 GMT", baseNow)).toBe(90);
    expect(parseRetryAfterSeconds("Sun, 20 Dec 2026 11:59:00 GMT", baseNow)).toBe(0);
    expect(parseRetryAfterSeconds("not-a-valid-header", baseNow)).toBeNull();
  });

  it("handles malformed JSON, network failures, timeouts, and background poll headers", async () => {
    const malformedFetch = vi.fn<typeof fetch>(
      async () => new Response("{bad-json", { status: 200 }),
    );
    const malformedClient = createApiClient({ baseUrl: "/api/v1", fetchImpl: malformedFetch });
    await expect(malformedClient.request("/auth/me")).rejects.toMatchObject({
      code: "invalid_response",
      status: 200,
    });

    const networkFetch = vi.fn<typeof fetch>(async () => {
      throw new TypeError("Failed to fetch");
    });
    const networkClient = createApiClient({ baseUrl: "/api/v1", fetchImpl: networkFetch });
    await expect(networkClient.request("/auth/me")).rejects.toMatchObject({
      code: "network_error",
      isNetworkError: true,
    });

    const slowFetch = vi.fn<typeof fetch>(
      (_input, init) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => {
            reject(new DOMException("Aborted", "AbortError"));
          });
        }),
    );
    const timeoutClient = createApiClient({
      baseUrl: "/api/v1",
      fetchImpl: slowFetch,
      timeoutMs: 25,
    });
    await expect(timeoutClient.request("/auth/me")).rejects.toMatchObject({
      code: "timeout_error",
      isTimeout: true,
    });

    const pollFetch = vi.fn<typeof fetch>(async (_input, init) => {
      expect(new Headers(init?.headers).get(BACKGROUND_POLL_HEADER_NAME)).toBe("1");
      return jsonResponse({ id: "s1" });
    });
    const pollClient = createApiClient({ baseUrl: "/api/v1", fetchImpl: pollFetch });
    await pollClient.request("/auth/session", { backgroundPoll: true });
    expect(pollFetch).toHaveBeenCalledTimes(1);
  });

  it("rejects stale in-flight CSRF results after invalidation so waiting mutations never use invalidated tokens", async () => {
    let csrfCalls = 0;
    let mutationCalls = 0;
    let resolveFirstCsrf!: (response: Response) => void;

    const fetchMock = vi.fn<typeof fetch>((input) => {
      const url = String(input);
      if (url === "/api/v1/auth/csrf") {
        csrfCalls += 1;
        if (csrfCalls === 1) {
          return new Promise<Response>((resolve) => {
            resolveFirstCsrf = resolve;
          });
        }
        return Promise.resolve(jsonResponse({ csrf_token: "fresh-csrf-token-v2" }));
      }
      if (url.startsWith("/api/v1/auth/sessions/")) {
        mutationCalls += 1;
        return Promise.resolve(new Response(null, { status: 204 }));
      }
      throw new Error(`Unexpected URL: ${url}`);
    });

    const client = createApiClient({ baseUrl: "/api/v1", fetchImpl: fetchMock });
    const authApi = createAuthApi(client);

    // Two concurrent mutations share one deduplicated GET /auth/csrf request.
    const firstMutation = authApi.revokeSession("session-a");
    const secondMutation = authApi.revokeSession("session-b");
    expect(csrfCalls).toBe(1);

    // Invalidate CSRF generation while the first GET /auth/csrf is still in flight.
    client.invalidateCsrf();
    resolveFirstCsrf(jsonResponse({ csrf_token: "stale-invalidated-token" }));

    await expect(firstMutation).rejects.toMatchObject({ code: "csrf_failed", status: 0 });
    await expect(secondMutation).rejects.toMatchObject({ code: "csrf_failed", status: 0 });
    expect(mutationCalls).toBe(0);
    expect(client.hasCachedCsrf()).toBe(false);

    // A subsequent request fetches a fresh CSRF token and succeeds.
    await authApi.revokeSession("session-c");
    expect(csrfCalls).toBe(2);
    expect(mutationCalls).toBe(1);
  });

  it("enforces timeouts and external cancellation during delayed success and error response body consumption", async () => {
    const createStalledBodyResponse = (status: number) =>
      ({
        ok: status >= 200 && status < 300,
        status,
        headers: new Headers({ "Content-Type": "application/json" }),
        body: { cancel: vi.fn(async () => undefined) },
        text: () => new Promise<string>(() => undefined),
      }) as unknown as Response;

    // 1. Timeout while reading a delayed 200 JSON body
    const slowSuccessFetch = vi.fn<typeof fetch>(async () => createStalledBodyResponse(200));
    const timeoutSuccessClient = createApiClient({
      baseUrl: "/api/v1",
      fetchImpl: slowSuccessFetch,
      timeoutMs: 30,
    });
    await expect(timeoutSuccessClient.request("/auth/me")).rejects.toMatchObject({
      code: "timeout_error",
      isTimeout: true,
    });

    // 2. Timeout while reading a delayed 503 error body on a POST mutation (never replayed)
    let postAttempts = 0;
    const slowErrorFetch = vi.fn<typeof fetch>(async (input) => {
      if (String(input) === "/api/v1/auth/csrf") {
        return jsonResponse({ csrf_token: "synthetic-token" });
      }
      postAttempts += 1;
      return createStalledBodyResponse(503);
    });
    const timeoutErrorClient = createApiClient({
      baseUrl: "/api/v1",
      fetchImpl: slowErrorFetch,
      timeoutMs: 30,
    });
    await expect(
      timeoutErrorClient.request("/auth/logout", { method: "POST", csrfScope: "session" }),
    ).rejects.toMatchObject({
      code: "timeout_error",
      isTimeout: true,
    });
    expect(postAttempts).toBe(1);

    // 3. External AbortSignal cancellation while response body is streaming
    const abortController = new AbortController();
    const cancelFetch = vi.fn<typeof fetch>(async () => createStalledBodyResponse(200));
    const cancelClient = createApiClient({
      baseUrl: "/api/v1",
      fetchImpl: cancelFetch,
      timeoutMs: 5_000,
    });
    const requestPromise = cancelClient.request("/auth/me", { signal: abortController.signal });
    await Promise.resolve();
    abortController.abort();

    await expect(requestPromise).rejects.toMatchObject({ name: "AbortError" });
  });
});
