import { getFrontendConfig } from "@/lib/env";
import { ApiError, buildApiErrorFromResponse, isAuthFailureError } from "@/services/apiError";
import { CsrfTokenManager, type CsrfScope } from "@/services/csrf";
import type { CsrfTokenResponse } from "@/types/auth";

export const CSRF_HEADER_NAME = "X-CSRF-Token";
export const BACKGROUND_POLL_HEADER_NAME = "X-ViralFlow-Background-Poll";
export const DEFAULT_REQUEST_TIMEOUT_MS = 15_000;

export type HttpMethod = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";

export interface ApiRequestOptions {
  method?: HttpMethod;
  body?: unknown;
  headers?: Record<string, string>;
  signal?: AbortSignal;
  timeoutMs?: number;
  /**
   * CSRF strategy for state-changing methods (POST, PUT, PATCH, DELETE).
   * Ignored for GET. Defaults to "session" on state-changing requests.
   */
  csrfScope?: CsrfScope | "none";
  /**
   * Marks read-only polling requests with X-ViralFlow-Background-Poll: 1.
   */
  backgroundPoll?: boolean;
}

export interface ApiClientConfig {
  baseUrl?: string;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
  getCurrentOrigin?: () => string | null;
}

function isStateChangingMethod(method: HttpMethod): boolean {
  return method === "POST" || method === "PUT" || method === "PATCH" || method === "DELETE";
}

function defaultGetCurrentOrigin(): string | null {
  if (typeof window !== "undefined" && window.location && window.location.origin) {
    return window.location.origin;
  }
  return null;
}

/**
 * Centralized typed HTTP client using native fetch.
 * - Defaults to same-origin `/api/v1` with `credentials: "include"`.
 * - Strictly blocks cross-origin requests for cookie-backed authentication APIs.
 * - Enforces bounded timeouts via AbortController.
 * - Automatically attaches in-memory `X-CSRF-Token` on state-changing requests.
 * - Never replays failed mutations automatically.
 */
export class ApiClient {
  private readonly baseUrl: string;
  private readonly fetchImpl: typeof fetch;
  private readonly defaultTimeoutMs: number;
  private readonly getCurrentOrigin: () => string | null;
  private readonly csrfManager: CsrfTokenManager;

  constructor(config: ApiClientConfig = {}) {
    this.baseUrl = (config.baseUrl ?? getFrontendConfig().apiBaseUrl).replace(/\/+$/, "");
    this.fetchImpl = config.fetchImpl ?? ((input, init) => globalThis.fetch(input, init));
    this.defaultTimeoutMs = config.timeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS;
    this.getCurrentOrigin = config.getCurrentOrigin ?? defaultGetCurrentOrigin;
    this.csrfManager = new CsrfTokenManager(() =>
      this.request<CsrfTokenResponse>("/auth/csrf", { method: "GET" }),
    );
  }

  invalidateCsrf(): void {
    this.csrfManager.invalidate();
  }

  hasCachedCsrf(scope?: CsrfScope): boolean {
    return this.csrfManager.hasCachedToken(scope);
  }

  getCsrfToken(scope: CsrfScope): Promise<string> {
    return this.csrfManager.getToken(scope);
  }

  private buildValidatedUrl(path: string): string {
    if (!path.startsWith("/") || path.startsWith("//") || path.includes("\\")) {
      throw new ApiError({
        status: 0,
        code: "cross_origin_blocked",
        message: "API request path must be a relative endpoint path.",
      });
    }

    const fullUrl = `${this.baseUrl}${path}`;

    // Relative path (e.g. /api/v1/auth/me) is always same-origin.
    if (fullUrl.startsWith("/")) {
      if (fullUrl.startsWith("//")) {
        throw new ApiError({
          status: 0,
          code: "cross_origin_blocked",
          message: "Protocol-relative API URLs are not permitted.",
        });
      }
      return fullUrl;
    }

    // Absolute API base URL must match the current browser origin for cookie auth safety.
    const currentOrigin = this.getCurrentOrigin();
    let parsed: URL;
    try {
      parsed = new URL(fullUrl);
    } catch {
      throw new ApiError({
        status: 0,
        code: "cross_origin_blocked",
        message: "Invalid API URL configuration.",
      });
    }

    if (currentOrigin !== null && parsed.origin !== currentOrigin) {
      throw new ApiError({
        status: 0,
        code: "cross_origin_blocked",
        message: "Cross-origin authentication requests are blocked.",
      });
    }

    return fullUrl;
  }

  async request<T>(path: string, options: ApiRequestOptions = {}): Promise<T> {
    const method: HttpMethod = options.method ?? "GET";
    const url = this.buildValidatedUrl(path);
    const headers = new Headers({
      Accept: "application/json",
    });

    if (options.headers) {
      for (const [key, value] of Object.entries(options.headers)) {
        headers.set(key, value);
      }
    }

    if (options.backgroundPoll && method === "GET") {
      headers.set(BACKGROUND_POLL_HEADER_NAME, "1");
    }

    let serializedBody: string | undefined;
    if (options.body !== undefined) {
      headers.set("Content-Type", "application/json");
      serializedBody = JSON.stringify(options.body);
    }

    if (isStateChangingMethod(method)) {
      const csrfScope = options.csrfScope ?? "session";
      if (csrfScope !== "none") {
        const csrfToken = await this.csrfManager.getToken(csrfScope);
        headers.set(CSRF_HEADER_NAME, csrfToken);
      }
    }

    const timeoutMs = options.timeoutMs ?? this.defaultTimeoutMs;
    const controller = new AbortController();
    let didTimeout = false;

    const externalSignal = options.signal;
    const handleExternalAbort = () => {
      controller.abort();
    };

    if (externalSignal) {
      if (externalSignal.aborted) {
        controller.abort();
      } else {
        externalSignal.addEventListener("abort", handleExternalAbort, { once: true });
      }
    }

    const timeoutId =
      timeoutMs > 0
        ? globalThis.setTimeout(() => {
            didTimeout = true;
            controller.abort();
          }, timeoutMs)
        : null;

    try {
      const response = await this.fetchImpl(url, {
        method,
        credentials: "include",
        cache: "no-store",
        headers,
        body: serializedBody,
        signal: controller.signal,
      });

      if (!response.ok) {
        const errorPayload = await this.tryParseJsonBody(response, controller.signal);
        const apiError = buildApiErrorFromResponse(
          response.status,
          errorPayload,
          response.headers.get("Retry-After"),
        );

        // Invalidate stale in-memory CSRF token on CSRF failure or session/auth expiry.
        // Do not invalidate the active session CSRF token on invalid reauth credentials.
        // Never replay mutations automatically.
        if (
          (apiError.status === 403 && apiError.code === "csrf_failed") ||
          isAuthFailureError(apiError)
        ) {
          this.csrfManager.invalidate();
        }

        throw apiError;
      }

      if (response.status === 204 || response.status === 205) {
        return undefined as T;
      }

      const rawText = await this.readTextWithSignal(response, controller.signal);
      if (rawText.trim() === "") {
        return undefined as T;
      }

      try {
        return JSON.parse(rawText) as T;
      } catch {
        throw new ApiError({
          status: response.status,
          code: "invalid_response",
          message: "Received a malformed JSON response from the server.",
        });
      }
    } catch (error) {
      if (error instanceof ApiError) {
        throw error;
      }

      if (didTimeout) {
        throw new ApiError({
          status: 0,
          code: "timeout_error",
          message: "The request timed out. Please check your connection and try again.",
          isTimeout: true,
        });
      }

      // Preserve explicit caller cancellation cleanly without classifying as backend outage.
      if (
        externalSignal?.aborted ||
        (error instanceof DOMException && error.name === "AbortError")
      ) {
        throw error instanceof DOMException
          ? error
          : new DOMException("The operation was aborted.", "AbortError");
      }

      throw new ApiError({
        status: 0,
        code: "network_error",
        message: "Unable to reach the ViralFlow backend. Please check your connection.",
        isNetworkError: true,
      });
    } finally {
      if (timeoutId !== null) {
        globalThis.clearTimeout(timeoutId);
      }
      if (externalSignal) {
        externalSignal.removeEventListener("abort", handleExternalAbort);
      }
    }
  }

  private async readTextWithSignal(response: Response, signal: AbortSignal): Promise<string> {
    if (signal.aborted) {
      void response.body?.cancel?.().catch(() => undefined);
      throw new DOMException("The operation was aborted.", "AbortError");
    }

    let onAbort: (() => void) | null = null;
    const abortPromise = new Promise<never>((_resolve, reject) => {
      onAbort = () => {
        void response.body?.cancel?.().catch(() => undefined);
        reject(new DOMException("The operation was aborted.", "AbortError"));
      };
      signal.addEventListener("abort", onAbort, { once: true });
    });

    try {
      return await Promise.race([response.text(), abortPromise]);
    } finally {
      if (onAbort) {
        signal.removeEventListener("abort", onAbort);
      }
    }
  }

  private async tryParseJsonBody(response: Response, signal: AbortSignal): Promise<unknown> {
    const rawText = await this.readTextWithSignal(response, signal);
    if (rawText.trim() === "") {
      return null;
    }
    try {
      return JSON.parse(rawText) as unknown;
    } catch {
      return null;
    }
  }
}

export function createApiClient(config?: ApiClientConfig): ApiClient {
  return new ApiClient(config);
}

export const apiClient = createApiClient();
