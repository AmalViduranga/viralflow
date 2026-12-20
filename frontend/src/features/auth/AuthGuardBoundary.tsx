import { Outlet } from "react-router";

/**
 * Integration boundary for future cookie-backed authentication guards (VF-020).
 * In VF-019, this intentionally renders routes without simulating or fabricating
 * an authenticated administrator session.
 */
export function AuthGuardBoundary() {
  return <Outlet />;
}
