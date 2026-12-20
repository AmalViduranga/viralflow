import { ShieldCheck, Tv } from "lucide-react";
import { Link } from "react-router";

import { ROUTES } from "@/app/routes";
import { PageContainer } from "@/components/layout/PageContainer";
import {
  Alert,
  Badge,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui";
import { useAuth } from "@/hooks/useAuth";

export function OverviewPage() {
  const { user, session } = useAuth();

  return (
    <PageContainer
      title="Overview"
      description="Monitor your editorial channels, publishing readiness, and active workspace status."
      actions={<Badge variant="success">Protected Session</Badge>}
    >
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle>Channels &amp; Publishing Queue</CardTitle>
              <Badge variant="default">Empty</Badge>
            </div>
            <CardDescription>
              No channels or scheduled short-form videos are connected yet.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <Alert variant="info" title="Workspace ready for channel setup">
              Channel workflows and live system health metrics will appear here once connected.
            </Alert>
            <div className="flex flex-wrap gap-3 pt-1">
              <Link
                to={ROUTES.CHANNELS}
                className="inline-flex min-h-[44px] items-center gap-2 rounded-lg bg-primary px-4 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-card"
              >
                <Tv className="h-4 w-4" aria-hidden="true" />
                <span>Explore Channels</span>
              </Link>
              <Link
                to={ROUTES.SESSIONS}
                className="inline-flex min-h-[44px] items-center gap-2 rounded-lg border border-border bg-surface-secondary px-4 text-sm font-medium text-foreground transition-colors hover:bg-accent-surface hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-card"
              >
                <ShieldCheck className="h-4 w-4" aria-hidden="true" />
                <span>Review Sessions</span>
              </Link>
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle>Account Status</CardTitle>
              <ShieldCheck className="h-4 w-4 text-accent" aria-hidden="true" />
            </div>
            <CardDescription>Current authenticated administrator session.</CardDescription>
          </CardHeader>
          <CardContent>
            <dl className="space-y-3 text-xs">
              <div className="flex items-center justify-between gap-2 border-b border-border pb-2.5">
                <dt className="text-foreground-muted">Administrator</dt>
                <dd className="truncate font-medium text-foreground">
                  {user?.email ?? "Signed in"}
                </dd>
              </div>
              <div className="flex items-center justify-between gap-2 border-b border-border pb-2.5">
                <dt className="text-foreground-muted">Two-Factor Auth</dt>
                <dd className="font-medium text-foreground">
                  {user?.mfa_enabled ? "Enabled" : "Required"}
                </dd>
              </div>
              <div className="flex items-center justify-between gap-2">
                <dt className="text-foreground-muted">Current Device</dt>
                <dd className="truncate font-medium text-foreground">
                  {session?.device_label ?? "Current browser"}
                </dd>
              </div>
            </dl>
          </CardContent>
        </Card>
      </div>
    </PageContainer>
  );
}
