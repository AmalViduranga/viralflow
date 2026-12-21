import { apiClient, type ApiClient } from "@/services/apiClient";
import type {
  ActiveSessionListResponse,
  AdminProfile,
  CsrfTokenResponse,
  CurrentSession,
  LoginChallengeResponse,
  LoginRequest,
  MfaCodeRequest,
  MfaEnrollConfirmResponse,
  MfaEnrollResponse,
  MfaRecoveryRequest,
  MfaRecoveryResponse,
  MfaVerifyResponse,
  PasswordChangeRequest,
  PasswordChangeResponse,
  RecoveryCodeRegenerateRequest,
  RecoveryCodeRegenerateResponse,
} from "@/types/auth";

export interface AuthApiClient {
  getCsrf: (signal?: AbortSignal) => Promise<CsrfTokenResponse>;
  getMe: (signal?: AbortSignal) => Promise<AdminProfile>;
  getCurrentSession: (options?: {
    signal?: AbortSignal;
    backgroundPoll?: boolean;
  }) => Promise<CurrentSession>;
  listSessions: (signal?: AbortSignal) => Promise<ActiveSessionListResponse>;
  login: (payload: LoginRequest, signal?: AbortSignal) => Promise<LoginChallengeResponse>;
  startMfaEnrollment: (signal?: AbortSignal) => Promise<MfaEnrollResponse>;
  confirmMfaEnrollment: (
    payload: MfaCodeRequest,
    signal?: AbortSignal,
  ) => Promise<MfaEnrollConfirmResponse>;
  verifyMfaCode: (payload: MfaCodeRequest, signal?: AbortSignal) => Promise<MfaVerifyResponse>;
  redeemMfaRecoveryCode: (
    payload: MfaRecoveryRequest,
    signal?: AbortSignal,
  ) => Promise<MfaRecoveryResponse>;
  logout: (signal?: AbortSignal) => Promise<void>;
  logoutAll: (signal?: AbortSignal) => Promise<void>;
  revokeSession: (sessionId: string, signal?: AbortSignal) => Promise<void>;
  changePassword: (
    payload: PasswordChangeRequest,
    signal?: AbortSignal,
  ) => Promise<PasswordChangeResponse>;
  regenerateRecoveryCodes: (
    payload: RecoveryCodeRegenerateRequest,
    signal?: AbortSignal,
  ) => Promise<RecoveryCodeRegenerateResponse>;
  invalidateCsrf: () => void;
}

export function createAuthApi(client: ApiClient = apiClient): AuthApiClient {
  return {
    getCsrf(signal) {
      return client.request<CsrfTokenResponse>("/auth/csrf", {
        method: "GET",
        signal,
      });
    },

    getMe(signal) {
      return client.request<AdminProfile>("/auth/me", {
        method: "GET",
        signal,
      });
    },

    getCurrentSession(options) {
      return client.request<CurrentSession>("/auth/session", {
        method: "GET",
        signal: options?.signal,
        backgroundPoll: options?.backgroundPoll ?? true,
      });
    },

    listSessions(signal) {
      return client.request<ActiveSessionListResponse>("/auth/sessions", {
        method: "GET",
        signal,
      });
    },

    login(payload, signal) {
      return client.request<LoginChallengeResponse>("/auth/login", {
        method: "POST",
        body: payload,
        csrfScope: "pre_auth",
        signal,
      });
    },

    startMfaEnrollment(signal) {
      return client.request<MfaEnrollResponse>("/auth/mfa/enroll", {
        method: "POST",
        body: {},
        csrfScope: "pre_auth",
        signal,
      });
    },

    async confirmMfaEnrollment(payload, signal) {
      const response = await client.request<MfaEnrollConfirmResponse>("/auth/mfa/enroll/confirm", {
        method: "POST",
        body: payload,
        csrfScope: "pre_auth",
        signal,
      });
      // Backend clears pre-auth CSRF cookie and promotes to a full session with a new session CSRF token.
      client.invalidateCsrf();
      return response;
    },

    async verifyMfaCode(payload, signal) {
      const response = await client.request<MfaVerifyResponse>("/auth/mfa/verify", {
        method: "POST",
        body: payload,
        csrfScope: "pre_auth",
        signal,
      });
      client.invalidateCsrf();
      return response;
    },

    async redeemMfaRecoveryCode(payload, signal) {
      const response = await client.request<MfaRecoveryResponse>("/auth/mfa/recovery", {
        method: "POST",
        body: payload,
        csrfScope: "pre_auth",
        signal,
      });
      client.invalidateCsrf();
      return response;
    },

    async logout(signal) {
      await client.request<void>("/auth/logout", {
        method: "POST",
        csrfScope: "session",
        signal,
      });
      client.invalidateCsrf();
    },

    async logoutAll(signal) {
      await client.request<void>("/auth/logout-all", {
        method: "POST",
        csrfScope: "session",
        signal,
      });
      client.invalidateCsrf();
    },

    revokeSession(sessionId, signal) {
      const encodedId = encodeURIComponent(sessionId);
      return client.request<void>(`/auth/sessions/${encodedId}`, {
        method: "DELETE",
        csrfScope: "session",
        signal,
      });
    },

    async changePassword(payload, signal) {
      const response = await client.request<PasswordChangeResponse>("/auth/password/change", {
        method: "POST",
        body: payload,
        csrfScope: "session",
        signal,
      });
      // Password change atomically rotates the current session and its bound CSRF token.
      client.invalidateCsrf();
      return response;
    },

    regenerateRecoveryCodes(payload, signal) {
      return client.request<RecoveryCodeRegenerateResponse>("/auth/mfa/recovery-codes/regenerate", {
        method: "POST",
        body: payload,
        csrfScope: "session",
        signal,
      });
    },

    invalidateCsrf() {
      client.invalidateCsrf();
    },
  };
}

export const authApi = createAuthApi();
