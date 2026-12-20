export interface HealthResponse {
  status: string;
  service: string;
  version: string;
}

export interface ReadinessResponse {
  status: "ready" | "not_ready";
  database: "connected" | "not_configured" | "unavailable";
}

export type OverallSystemStatus = "healthy" | "degraded" | "unavailable" | "offline";

export type ServiceCheckState = "healthy" | "degraded" | "unavailable" | "offline";

export interface SystemHealthSnapshot {
  overallStatus: OverallSystemStatus;
  apiStatus: ServiceCheckState;
  databaseStatus: ServiceCheckState;
  serviceName: string | null;
  serviceVersion: string | null;
  databaseDetail: "connected" | "not_configured" | "unavailable" | "unknown";
  checkedAt: string;
  isHealthyCheck: boolean;
  errorMessage: string | null;
}
