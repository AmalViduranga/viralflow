import { ApiError } from "@/services/apiError";
import type { CsrfTokenResponse } from "@/types/auth";

export type CsrfScope = "pre_auth" | "session";

interface CachedCsrfEntry {
  token: string;
  scope: CsrfScope;
}

const MAX_CSRF_TOKEN_LENGTH = 256;
const PRINTABLE_ASCII_PATTERN = /^[\x21-\x7E]+$/;

function validateCsrfTokenValue(value: unknown): string {
  if (
    typeof value !== "string" ||
    value.length === 0 ||
    value.length > MAX_CSRF_TOKEN_LENGTH ||
    !PRINTABLE_ASCII_PATTERN.test(value)
  ) {
    throw new ApiError({
      status: 0,
      code: "invalid_response",
      message: "Received an invalid CSRF token response from the server.",
    });
  }

  return value;
}

/**
 * In-memory CSRF token lifecycle manager.
 * - Never writes CSRF tokens to localStorage, sessionStorage, or DOM attributes.
 * - Deduplicates concurrent GET /auth/csrf requests per scope.
 * - Uses a monotonic generation counter so tokens fetched before an invalidation
 *   (e.g., auth transition, session rotation, logout, or 403 csrf_failed) are discarded.
 */
export class CsrfTokenManager {
  private cached: CachedCsrfEntry | null = null;
  private inFlight: { scope: CsrfScope; generation: number; promise: Promise<string> } | null =
    null;
  private generation = 0;

  private readonly fetchTokenFn: () => Promise<CsrfTokenResponse>;

  constructor(fetchTokenFn: () => Promise<CsrfTokenResponse>) {
    this.fetchTokenFn = fetchTokenFn;
  }

  async getToken(scope: CsrfScope): Promise<string> {
    if (this.cached && this.cached.scope === scope) {
      return this.cached.token;
    }

    if (
      this.inFlight &&
      this.inFlight.scope === scope &&
      this.inFlight.generation === this.generation
    ) {
      return this.inFlight.promise;
    }

    const requestGeneration = this.generation;
    const promise = this.fetchTokenFn()
      .then((payload) => {
        if (this.generation !== requestGeneration) {
          throw new ApiError({
            status: 0,
            code: "csrf_failed",
            message: "Security token changed while preparing the request. Please try again.",
          });
        }
        const token = validateCsrfTokenValue(payload?.csrf_token);
        this.cached = { token, scope };
        return token;
      })
      .finally(() => {
        if (this.inFlight && this.inFlight.promise === promise) {
          this.inFlight = null;
        }
      });

    this.inFlight = { scope, generation: requestGeneration, promise };
    return promise;
  }

  invalidate(): void {
    this.generation += 1;
    this.cached = null;
    this.inFlight = null;
  }

  hasCachedToken(scope?: CsrfScope): boolean {
    if (!this.cached) {
      return false;
    }
    return scope ? this.cached.scope === scope : true;
  }
}
