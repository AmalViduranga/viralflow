import type { ApiErrorCode } from "@/types/auth";

const KNOWN_API_ERROR_CODES = new Set<string>([
  "unauthenticated",
  "session_expired",
  "invalid_credentials",
  "invalid_challenge",
  "invalid_mfa_code",
  "mfa_already_active",
  "csrf_failed",
  "origin_not_allowed",
  "forbidden",
  "session_not_found",
  "channel_not_found",
  "slug_already_exists",
  "version_conflict",
  "invalid_state_transition",
  "slug_immutable_after_activation",
  "channel_archived",
  "duplicate_schedule_slot",
  "destination_not_found",
  "destination_platform_exists",
  "oauth_connection_required",
  "job_not_found",
  "invalid_job_state",
  "job_idempotency_conflict",
  "active_retry_already_exists",
  "mock_jobs_disabled",
  "channel_queue_limit_reached",
  "queue_capacity_exceeded",
  "unsupported_job_type",
  "payload_too_large",
  "service_unavailable",
  "weak_password",
  "validation_error",
  "rate_limited",
  "auth_unavailable",
  "cross_origin_blocked",
  "network_error",
  "timeout_error",
  "invalid_response",
  "http_error",
]);

export interface ApiErrorOptions {
  status: number;
  code: ApiErrorCode;
  message: string;
  retryAfterSeconds?: number | null;
  isNetworkError?: boolean;
  isTimeout?: boolean;
  fieldMessages?: readonly string[];
  existingRetryJobId?: string | null;
}

/**
 * Sanitized HTTP and transport error representation.
 * Never embeds raw request headers, cookies, CSRF tokens, passwords, or secrets.
 */
export class ApiError extends Error {
  readonly status: number;
  readonly code: ApiErrorCode;
  readonly retryAfterSeconds: number | null;
  readonly isNetworkError: boolean;
  readonly isTimeout: boolean;
  readonly fieldMessages: readonly string[];
  readonly existingRetryJobId: string | null;

  constructor(options: ApiErrorOptions) {
    super(options.message);
    this.name = "ApiError";
    this.status = options.status;
    this.code = options.code;
    this.retryAfterSeconds = options.retryAfterSeconds ?? null;
    this.isNetworkError = options.isNetworkError ?? false;
    this.isTimeout = options.isTimeout ?? false;
    this.fieldMessages = options.fieldMessages ? [...options.fieldMessages] : [];
    this.existingRetryJobId = options.existingRetryJobId ?? null;
  }

  toJSON() {
    return {
      name: this.name,
      status: this.status,
      code: this.code,
      message: this.message,
      retryAfterSeconds: this.retryAfterSeconds,
      isNetworkError: this.isNetworkError,
      isTimeout: this.isTimeout,
    };
  }
}

export function isApiError(error: unknown): error is ApiError {
  return error instanceof ApiError;
}

export function isSessionExpiredError(error: unknown): boolean {
  return isApiError(error) && error.status === 401 && error.code === "session_expired";
}

export function isAuthFailureError(error: unknown): boolean {
  return (
    isApiError(error) &&
    error.status === 401 &&
    (error.code === "unauthenticated" ||
      error.code === "session_expired" ||
      error.code === "invalid_challenge")
  );
}

export function isBackendUnavailableError(error: unknown): boolean {
  if (!isApiError(error)) {
    return false;
  }

  return (
    error.isNetworkError ||
    error.isTimeout ||
    error.status === 500 ||
    error.status === 502 ||
    error.status === 503 ||
    error.status === 504 ||
    error.code === "auth_unavailable"
  );
}

/**
 * Parse an HTTP Retry-After header (delta-seconds or HTTP-date) into whole seconds.
 */
export function parseRetryAfterSeconds(
  headerValue: string | null | undefined,
  nowMs: number = Date.now(),
): number | null {
  if (!headerValue) {
    return null;
  }

  const trimmed = headerValue.trim();
  if (trimmed === "") {
    return null;
  }

  if (/^\d+$/.test(trimmed)) {
    const parsed = Number.parseInt(trimmed, 10);
    return Number.isSafeInteger(parsed) && parsed >= 0 ? parsed : null;
  }

  const timestampMs = Date.parse(trimmed);
  if (Number.isNaN(timestampMs)) {
    return null;
  }

  const deltaSeconds = Math.ceil((timestampMs - nowMs) / 1000);
  return deltaSeconds > 0 ? deltaSeconds : 0;
}

function defaultCodeForStatus(status: number): ApiErrorCode {
  switch (status) {
    case 401:
      return "unauthenticated";
    case 403:
      return "forbidden";
    case 404:
      return "http_error";
    case 422:
      return "validation_error";
    case 429:
      return "rate_limited";
    case 503:
      return "auth_unavailable";
    default:
      return "http_error";
  }
}

function defaultMessageForStatus(status: number, retryAfterSeconds: number | null): string {
  switch (status) {
    case 401:
      return "Authentication is required.";
    case 403:
      return "You do not have permission to perform this action.";
    case 404:
      return "The requested resource was not found.";
    case 409:
      return "This resource changed elsewhere. Refresh and try again.";
    case 422:
      return "The submitted request could not be validated.";
    case 429:
      return retryAfterSeconds !== null && retryAfterSeconds > 0
        ? `Too many requests. Try again in ${retryAfterSeconds} seconds.`
        : "Too many requests. Please try again later.";
    case 503:
      return "The service is temporarily unavailable. Please try again shortly.";
    case 500:
    case 502:
    case 504:
      return "An unexpected server error occurred. Please try again shortly.";
    default:
      return "The request could not be completed.";
  }
}

function sanitizeServerMessage(raw: unknown, fallback: string): string {
  if (typeof raw !== "string") {
    return fallback;
  }

  const cleaned = raw.trim();
  if (cleaned === "" || cleaned.length > 300) {
    return fallback;
  }

  return cleaned;
}

function extractValidationMessages(detail: unknown): string[] {
  if (!Array.isArray(detail)) {
    return [];
  }

  const messages: string[] = [];
  for (const item of detail) {
    if (item && typeof item === "object" && "msg" in item) {
      const msg = (item as { msg?: unknown }).msg;
      if (typeof msg === "string" && msg.trim() !== "" && msg.length <= 200) {
        messages.push(msg.trim());
      }
    }
    if (messages.length >= 5) {
      break;
    }
  }
  return messages;
}

/**
 * Convert a non-2xx HTTP response and parsed JSON body (if any) into a sanitized ApiError.
 */
export function buildApiErrorFromResponse(
  status: number,
  body: unknown,
  retryAfterHeader: string | null,
  nowMs?: number,
): ApiError {
  const retryAfterSeconds = parseRetryAfterSeconds(retryAfterHeader, nowMs);
  let code = defaultCodeForStatus(status);
  let message = defaultMessageForStatus(status, retryAfterSeconds);
  let fieldMessages: string[] = [];
  let existingRetryJobId: string | null = null;

  if (body && typeof body === "object" && "detail" in body) {
    const detail = (body as { detail?: unknown }).detail;

    if (detail && typeof detail === "object" && !Array.isArray(detail)) {
      const detailRecord = detail as {
        code?: unknown;
        message?: unknown;
        existing_retry_job_id?: unknown;
      };
      if (typeof detailRecord.code === "string" && KNOWN_API_ERROR_CODES.has(detailRecord.code)) {
        code = detailRecord.code as ApiErrorCode;
      }
      if (status < 500 || status === 503) {
        message = sanitizeServerMessage(detailRecord.message, message);
      }
      if (
        typeof detailRecord.existing_retry_job_id === "string" &&
        detailRecord.existing_retry_job_id.trim() !== "" &&
        detailRecord.existing_retry_job_id.length <= 64
      ) {
        existingRetryJobId = detailRecord.existing_retry_job_id.trim();
      }
    } else if (status === 422 && Array.isArray(detail)) {
      code = "validation_error";
      fieldMessages = extractValidationMessages(detail);
      if (fieldMessages.length > 0) {
        message = fieldMessages[0] ?? message;
      }
    }
  }

  return new ApiError({
    status,
    code,
    message,
    retryAfterSeconds,
    fieldMessages,
    existingRetryJobId,
  });
}
