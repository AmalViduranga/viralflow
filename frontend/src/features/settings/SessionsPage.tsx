import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Clock,
  Globe,
  Laptop,
  LogOut,
  MonitorSmartphone,
  RefreshCw,
  ShieldCheck,
  Smartphone,
  Trash2,
} from "lucide-react";
import { useMemo, useRef, useState } from "react";

import { AUTH_QUERY_KEYS } from "@/app/queryClient";
import { PageContainer } from "@/components/layout/PageContainer";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  ConfirmDialog,
  Skeleton,
} from "@/components/ui";
import { useAuth } from "@/hooks/useAuth";
import { isApiError, isAuthFailureError, isBackendUnavailableError } from "@/services/apiError";
import type { ActiveSessionItem } from "@/types/auth";

const MAX_ACTIVE_SESSIONS = 10;

function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) return "Unknown";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return "Unknown";
  return new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(parsed);
}

function isMobileLabel(label: string): boolean {
  return /ios|iphone|ipad|android|mobile/i.test(label);
}

export function SessionsPage() {
  const { api, logoutAll, clearAuthenticatedSession, handleUnauthorized } = useAuth();
  const queryClient = useQueryClient();

  const [sessionToRevoke, setSessionToRevoke] = useState<ActiveSessionItem | null>(null);
  const [confirmLogoutAll, setConfirmLogoutAll] = useState(false);
  const [actionBusy, setActionBusy] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const actionBusyRef = useRef(false);

  const sessionsQuery = useQuery({
    queryKey: AUTH_QUERY_KEYS.sessions,
    queryFn: async ({ signal }) => {
      try {
        return await api.listSessions(signal);
      } catch (error) {
        if (isApiError(error) && isAuthFailureError(error)) {
          handleUnauthorized(error);
        }
        throw error;
      }
    },
    staleTime: 0,
  });

  const sortedSessions = useMemo(() => {
    const items = sessionsQuery.data?.sessions ?? [];
    return [...items].sort((a, b) => {
      if (a.is_current && !b.is_current) return -1;
      if (!a.is_current && b.is_current) return 1;
      return Date.parse(b.last_activity_at) - Date.parse(a.last_activity_at);
    });
  }, [sessionsQuery.data]);

  async function handleConfirmRevoke() {
    if (!sessionToRevoke || actionBusyRef.current) {
      return;
    }

    const target = sessionToRevoke;
    actionBusyRef.current = true;
    setActionBusy(true);
    setActionError(null);
    setStatusMessage(null);

    try {
      await api.revokeSession(target.id);
      setSessionToRevoke(null);

      if (target.is_current) {
        // Backend cleared the current session cookie; clear local auth state cleanly.
        clearAuthenticatedSession();
        return;
      }

      setStatusMessage(`Signed out "${target.device_label}".`);
      await queryClient.invalidateQueries({ queryKey: AUTH_QUERY_KEYS.sessions });
    } catch (error) {
      setSessionToRevoke(null);
      if (isApiError(error) && isAuthFailureError(error)) {
        handleUnauthorized(error);
        return;
      }
      if (isApiError(error)) {
        if (error.status === 404 || error.code === "session_not_found") {
          setStatusMessage("That session was already signed out or expired.");
          await queryClient.invalidateQueries({ queryKey: AUTH_QUERY_KEYS.sessions });
        } else if (error.status === 403 && error.code === "csrf_failed") {
          setActionError("Security verification refreshed. Please try revoking the session again.");
        } else if (error.status === 429 || error.code === "rate_limited") {
          setActionError("Too many requests. Please wait briefly before trying again.");
        } else if (isBackendUnavailableError(error)) {
          setActionError("Unable to reach the authentication service right now. Please try again.");
        } else {
          setActionError(error.message);
        }
      } else {
        setActionError("Unable to revoke the selected session right now.");
      }
    } finally {
      actionBusyRef.current = false;
      setActionBusy(false);
    }
  }

  async function handleConfirmLogoutAll() {
    if (actionBusyRef.current) {
      return;
    }

    actionBusyRef.current = true;
    setActionBusy(true);
    setActionError(null);
    setStatusMessage(null);

    try {
      await logoutAll();
      setConfirmLogoutAll(false);
    } catch (error) {
      setConfirmLogoutAll(false);
      if (isApiError(error)) {
        if (error.status === 403 && error.code === "csrf_failed") {
          setActionError("Security verification refreshed. Please try signing out again.");
        } else if (isBackendUnavailableError(error)) {
          setActionError("Unable to reach the authentication service right now. Please try again.");
        } else {
          setActionError(error.message);
        }
      } else {
        setActionError("Unable to sign out all devices right now.");
      }
    } finally {
      actionBusyRef.current = false;
      setActionBusy(false);
    }
  }

  const loadErrorMessage =
    sessionsQuery.isError && !isAuthFailureError(sessionsQuery.error)
      ? isApiError(sessionsQuery.error)
        ? sessionsQuery.error.message
        : "Unable to load active sessions right now."
      : null;

  return (
    <PageContainer
      title="Sessions"
      description="Inspect active desktop and mobile administrator sessions, revoke individual devices, or sign out everywhere."
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant="accent">
            {sortedSessions.length} / {MAX_ACTIVE_SESSIONS} active
          </Badge>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={sessionsQuery.isFetching || actionBusy}
            aria-label="Refresh active sessions"
            onClick={() => {
              setStatusMessage(null);
              setActionError(null);
              void sessionsQuery.refetch();
            }}
            className="min-h-[40px]"
          >
            <RefreshCw
              className={sessionsQuery.isFetching ? "h-4 w-4 animate-spin" : "h-4 w-4"}
              aria-hidden="true"
            />
            <span>Refresh</span>
          </Button>
          <Button
            type="button"
            variant="destructive"
            size="sm"
            disabled={actionBusy || sortedSessions.length === 0}
            onClick={() => setConfirmLogoutAll(true)}
            className="min-h-[40px]"
          >
            <LogOut className="h-4 w-4" aria-hidden="true" />
            <span>Sign out all devices</span>
          </Button>
        </div>
      }
    >
      {statusMessage && (
        <Alert variant="success" title="Session updated">
          {statusMessage}
        </Alert>
      )}

      {actionError && (
        <Alert variant="error" title="Session action failed">
          {actionError}
        </Alert>
      )}

      {loadErrorMessage && (
        <Alert variant="error" title="Could not load sessions">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <span>{loadErrorMessage}</span>
            <Button
              type="button"
              variant="secondary"
              size="sm"
              onClick={() => {
                void sessionsQuery.refetch();
              }}
            >
              Try again
            </Button>
          </div>
        </Alert>
      )}

      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle>Active Devices</CardTitle>
              <CardDescription>
                Each device holds an independent session with 30-minute idle and 24-hour absolute
                expiration.
              </CardDescription>
            </div>
            <ShieldCheck className="h-5 w-5 text-accent" aria-hidden="true" />
          </div>
        </CardHeader>
        <CardContent>
          {sessionsQuery.isPending ? (
            <div className="space-y-3" aria-busy="true" aria-label="Loading active sessions">
              <Skeleton className="h-24 w-full rounded-xl" />
              <Skeleton className="h-24 w-full rounded-xl" />
            </div>
          ) : sortedSessions.length === 0 ? (
            <div className="rounded-xl border border-border bg-surface-secondary/60 p-6 text-center">
              <MonitorSmartphone
                className="mx-auto mb-2 h-6 w-6 text-foreground-muted"
                aria-hidden="true"
              />
              <p className="text-sm font-medium text-foreground">No active sessions found</p>
              <p className="mt-1 text-xs text-foreground-muted">
                Refresh to check current administrator sessions.
              </p>
            </div>
          ) : (
            <ul className="space-y-3" aria-label="Active administrator sessions">
              {sortedSessions.map((item) => {
                const DeviceIcon = isMobileLabel(item.device_label) ? Smartphone : Laptop;
                return (
                  <li
                    key={item.id}
                    className="flex flex-col justify-between gap-4 rounded-xl border border-border bg-surface-secondary/60 p-4 sm:flex-row sm:items-center"
                  >
                    <div className="min-w-0 space-y-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-accent-surface text-accent">
                          <DeviceIcon className="h-4 w-4" aria-hidden="true" />
                        </span>
                        <p className="truncate text-sm font-semibold text-foreground">
                          {item.device_label}
                        </p>
                        {item.is_current && <Badge variant="success">Current device</Badge>}
                      </div>

                      <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-foreground-muted">
                        {item.ip_prefix && (
                          <span className="inline-flex items-center gap-1">
                            <Globe className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                            <span>Network: {item.ip_prefix}</span>
                          </span>
                        )}
                        <span className="inline-flex items-center gap-1">
                          <Clock className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                          <span>Last active: {formatTimestamp(item.last_activity_at)}</span>
                        </span>
                        <span>Signed in: {formatTimestamp(item.created_at)}</span>
                        <span>Idle expiry: {formatTimestamp(item.idle_expires_at)}</span>
                        <span>Max expiry: {formatTimestamp(item.absolute_expires_at)}</span>
                      </div>
                    </div>

                    <div className="shrink-0">
                      <Button
                        type="button"
                        variant={item.is_current ? "secondary" : "destructive"}
                        size="sm"
                        disabled={actionBusy}
                        onClick={() => setSessionToRevoke(item)}
                        className="w-full min-h-[44px] sm:w-auto"
                      >
                        <Trash2 className="h-4 w-4" aria-hidden="true" />
                        <span>{item.is_current ? "Sign out device" : "Revoke"}</span>
                      </Button>
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </CardContent>
      </Card>

      <ConfirmDialog
        open={sessionToRevoke !== null}
        title={
          sessionToRevoke?.is_current ? "Sign out current device?" : "Revoke remote device session?"
        }
        description={
          sessionToRevoke?.is_current
            ? `Signing out "${sessionToRevoke.device_label}" will immediately end your current browser session and return you to the sign-in screen.`
            : `Revoking "${sessionToRevoke?.device_label ?? "this device"}" will immediately sign it out without affecting your current session.`
        }
        confirmLabel={sessionToRevoke?.is_current ? "Sign out" : "Revoke session"}
        variant="danger"
        isBusy={actionBusy}
        onConfirm={() => {
          void handleConfirmRevoke();
        }}
        onCancel={() => setSessionToRevoke(null)}
      />

      <ConfirmDialog
        open={confirmLogoutAll}
        title="Sign out all devices?"
        description="This immediately revokes every active desktop and mobile session—including this browser—and invalidates any pending sign-in challenges."
        confirmLabel="Sign out everywhere"
        variant="danger"
        isBusy={actionBusy}
        onConfirm={() => {
          void handleConfirmLogoutAll();
        }}
        onCancel={() => setConfirmLogoutAll(false)}
      />
    </PageContainer>
  );
}
