export type LoginChallengeStatus = "mfa_required" | "mfa_enrollment_required";

export interface CsrfTokenResponse {
  csrf_token: string;
}

export interface LoginRequest {
  email: string;
  password: string;
}

export interface LoginChallengeResponse {
  status: LoginChallengeStatus;
  challenge_expires_at: string;
}

export interface AdminProfile {
  id: string;
  email: string;
  is_active: boolean;
  mfa_enabled: boolean;
  remaining_recovery_codes: number;
  last_login_at: string | null;
}

export interface CurrentSession {
  id: string;
  device_label: string;
  ip_prefix: string | null;
  created_at: string;
  last_activity_at: string;
  idle_expires_at: string;
  absolute_expires_at: string;
}

export interface ActiveSessionItem extends CurrentSession {
  is_current: boolean;
}

export interface ActiveSessionListResponse {
  sessions: ActiveSessionItem[];
}

export interface MfaEnrollResponse {
  otpauth_uri: string;
  manual_entry_key: string;
  issuer: string;
  digits: number;
  period_seconds: number;
}

export interface MfaCodeRequest {
  code: string;
}

export interface MfaRecoveryRequest {
  recovery_code: string;
}

export interface PromotedSessionSummary {
  id: string;
  device_label: string;
  idle_expires_at: string;
  absolute_expires_at: string;
}

export interface MfaEnrollConfirmResponse {
  status: "authenticated";
  mfa_enabled: boolean;
  recovery_codes: string[];
  session: PromotedSessionSummary;
}

export interface MfaVerifyResponse {
  status: "authenticated";
  session: PromotedSessionSummary;
}

export interface MfaRecoveryResponse {
  status: "authenticated";
  remaining_recovery_codes: number;
  session: PromotedSessionSummary;
}

export interface PasswordChangeRequest {
  current_password: string;
  new_password: string;
  totp_code: string;
}

export interface PasswordChangeResponse {
  status: "password_changed";
  other_sessions_revoked: boolean;
}

export interface RecoveryCodeRegenerateRequest {
  current_password: string;
  totp_code: string;
}

export interface RecoveryCodeRegenerateResponse {
  recovery_codes: string[];
}

export type ApiErrorCode =
  | "unauthenticated"
  | "session_expired"
  | "invalid_credentials"
  | "invalid_challenge"
  | "invalid_mfa_code"
  | "mfa_already_active"
  | "csrf_failed"
  | "origin_not_allowed"
  | "forbidden"
  | "session_not_found"
  | "channel_not_found"
  | "slug_already_exists"
  | "version_conflict"
  | "invalid_state_transition"
  | "slug_immutable_after_activation"
  | "channel_archived"
  | "duplicate_schedule_slot"
  | "destination_not_found"
  | "destination_platform_exists"
  | "oauth_connection_required"
  | "job_not_found"
  | "invalid_job_state"
  | "job_idempotency_conflict"
  | "active_retry_already_exists"
  | "mock_jobs_disabled"
  | "channel_queue_limit_reached"
  | "queue_capacity_exceeded"
  | "unsupported_job_type"
  | "payload_too_large"
  | "service_unavailable"
  | "weak_password"
  | "validation_error"
  | "rate_limited"
  | "auth_unavailable"
  | "cross_origin_blocked"
  | "network_error"
  | "timeout_error"
  | "invalid_response"
  | "http_error";

export type AuthStatus =
  | "initializing"
  | "authenticated"
  | "unauthenticated"
  | "mfa_challenge_pending"
  | "session_expired"
  | "backend_unavailable";

export interface PendingMfaChallenge {
  status: LoginChallengeStatus;
  challengeExpiresAt: string;
}
