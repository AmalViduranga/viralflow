import { getFrontendConfig } from "@/lib/env";
import { createApiClient, type ApiClient } from "@/services/apiClient";
import { isApiError } from "@/services/apiError";
import type {
  HealthResponse,
  ReadinessResponse,
  ServiceCheckState,
  SystemHealthSnapshot,
} from "@/types/health";

export interface HealthApiClient {
  getHealth: (signal?: AbortSignal) => Promise<HealthResponse>;
  getReadiness: (signal?: AbortSignal) => Promise<ReadinessResponse>;
  getSystemHealthSnapshot: (signal?: AbortSignal) => Promise<SystemHealthSnapshot>;
}

/**
 * Derive the same-origin root base URL for root-mounted `/health` and `/ready` endpoints.
 * When `VITE_API_BASE_URL` is a relative path (default `/api/v1`), root endpoints live at `""`
 * (`/health`, `/ready`). When an explicit same-origin URL is configured, preserve its origin.
 */
export function resolveRootBaseUrl(apiBaseUrl: string = getFrontendConfig().apiBaseUrl): string {
  if (apiBaseUrl.startsWith("/")) {
    return "";
  }
  try {
    return new URL(apiBaseUrl).origin;
  } catch {
    return "";
  }
}

function isBrowserOffline(): boolean {
  return typeof navigator !== "undefined" && navigator.onLine === false;
}

function isValidHealthResponse(payload: unknown): payload is HealthResponse {
  return (
    Boolean(payload) &&
    typeof payload === "object" &&
    typeof (payload as HealthResponse).status === "string" &&
    typeof (payload as HealthResponse).service === "string" &&
    typeof (payload as HealthResponse).version === "string"
  );
}

function isValidReadinessResponse(payload: unknown): payload is ReadinessResponse {
  if (!payload || typeof payload !== "object") {
    return false;
  }
  const candidate = payload as ReadinessResponse;
  return (
    (candidate.status === "ready" || candidate.status === "not_ready") &&
    (candidate.database === "connected" ||
      candidate.database === "not_configured" ||
      candidate.database === "unavailable")
  );
}

export function createHealthApi(
  client: ApiClient = createApiClient({ baseUrl: resolveRootBaseUrl() }),
): HealthApiClient {
  const getHealth = (signal?: AbortSignal) =>
    client.request<HealthResponse>("/health", {
      method: "GET",
      backgroundPoll: true,
      signal,
    });

  const getReadiness = (signal?: AbortSignal) =>
    client.request<ReadinessResponse>("/ready", {
      method: "GET",
      backgroundPoll: true,
      signal,
    });

  return {
    getHealth,
    getReadiness,

    async getSystemHealthSnapshot(signal?: AbortSignal): Promise<SystemHealthSnapshot> {
      const checkedAt = new Date().toISOString();

      if (isBrowserOffline()) {
        return {
          overallStatus: "offline",
          apiStatus: "offline",
          databaseStatus: "offline",
          serviceName: null,
          serviceVersion: null,
          databaseDetail: "unknown",
          checkedAt,
          isHealthyCheck: false,
          errorMessage: "Browser is offline. Health monitoring resumes automatically once online.",
        };
      }

      const [healthOutcome, readyOutcome] = await Promise.allSettled([
        getHealth(signal),
        getReadiness(signal),
      ]);

      // Propagate explicit caller aborts cleanly so TanStack Query handles cancellation.
      for (const outcome of [healthOutcome, readyOutcome]) {
        if (
          outcome.status === "rejected" &&
          outcome.reason instanceof DOMException &&
          outcome.reason.name === "AbortError"
        ) {
          throw outcome.reason;
        }
      }

      let apiStatus: ServiceCheckState = "unavailable";
      let serviceName: string | null = null;
      let serviceVersion: string | null = null;
      let healthNetworkFailure = false;

      if (healthOutcome.status === "fulfilled" && isValidHealthResponse(healthOutcome.value)) {
        serviceName = healthOutcome.value.service;
        serviceVersion = healthOutcome.value.version;
        apiStatus = healthOutcome.value.status === "healthy" ? "healthy" : "degraded";
      } else if (healthOutcome.status === "rejected" && isApiError(healthOutcome.reason)) {
        healthNetworkFailure =
          healthOutcome.reason.isNetworkError || healthOutcome.reason.isTimeout;
        apiStatus = "unavailable";
      }

      let databaseStatus: ServiceCheckState = "unavailable";
      let databaseDetail: SystemHealthSnapshot["databaseDetail"] = "unknown";

      if (readyOutcome.status === "fulfilled" && isValidReadinessResponse(readyOutcome.value)) {
        databaseDetail = readyOutcome.value.database;
        databaseStatus =
          readyOutcome.value.status === "ready" && readyOutcome.value.database === "connected"
            ? "healthy"
            : "degraded";
      } else if (readyOutcome.status === "rejected" && isApiError(readyOutcome.reason)) {
        if (readyOutcome.reason.status === 503) {
          databaseStatus = "degraded";
          databaseDetail = "unavailable";
        } else {
          databaseStatus = "unavailable";
          databaseDetail = "unknown";
        }
      }

      if (apiStatus === "healthy" && databaseStatus === "healthy") {
        return {
          overallStatus: "healthy",
          apiStatus,
          databaseStatus,
          serviceName,
          serviceVersion,
          databaseDetail,
          checkedAt,
          isHealthyCheck: true,
          errorMessage: null,
        };
      }

      if (apiStatus === "healthy" && databaseStatus !== "healthy") {
        return {
          overallStatus: "degraded",
          apiStatus,
          databaseStatus,
          serviceName,
          serviceVersion,
          databaseDetail,
          checkedAt,
          isHealthyCheck: false,
          errorMessage:
            "API liveness succeeded, but database readiness is degraded. Check PostgreSQL connectivity.",
        };
      }

      return {
        overallStatus: "unavailable",
        apiStatus,
        databaseStatus,
        serviceName,
        serviceVersion,
        databaseDetail,
        checkedAt,
        isHealthyCheck: false,
        errorMessage: healthNetworkFailure
          ? "Unable to reach the ViralFlow backend. Check network connectivity and service status."
          : "The ViralFlow backend service is currently unavailable.",
      };
    },
  };
}

export const healthApi = createHealthApi();
