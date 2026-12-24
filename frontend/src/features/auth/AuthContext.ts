import { createContext } from "react";

import type { ApiError } from "@/services/apiError";
import type { AuthApiClient } from "@/services/authApi";
import type {
  AdminProfile,
  AuthStatus,
  CurrentSession,
  LoginChallengeResponse,
  PendingMfaChallenge,
} from "@/types/auth";

export interface AuthContextValue {
  api: AuthApiClient;
  status: AuthStatus;
  user: AdminProfile | null;
  session: CurrentSession | null;
  pendingChallenge: PendingMfaChallenge | null;
  error: ApiError | null;
  isBackendDegraded: boolean;
  isBusy: boolean;
  retryAuthCheck: () => Promise<void>;
  revalidateSession: () => Promise<void>;
  refreshAccountState: () => Promise<void>;
  clearAuthenticatedSession: () => void;
  logout: () => Promise<void>;
  logoutAll: () => Promise<void>;
  setMfaChallengePending: (challenge: LoginChallengeResponse) => void;
  clearMfaChallenge: () => void;
  completeAuthentication: () => Promise<void>;
  handleUnauthorized: (error?: ApiError) => void;
}

export const AuthContext = createContext<AuthContextValue | null>(null);
