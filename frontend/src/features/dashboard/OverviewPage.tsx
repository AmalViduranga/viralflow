import { Activity, ShieldCheck, Tv } from "lucide-react";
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
import { getFrontendConfig } from "@/lib/env";

export function OverviewPage() {
  const { apiBaseUrl } = getFrontendConfig();

  return (
    <PageContainer
      title="Overview"
      description="Private ViralFlow operations workspace. Live backend health and authenticated channel workflows will populate this dashboard in upcoming Milestone 03 tasks."
      actions={<Badge variant="accent">Shell Ready</Badge>}
    >
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle>Channels &amp; Publishing Queue</CardTitle>
              <Badge variant="default">Empty state</Badge>
            </div>
            <CardDescription>
              No channels or scheduled videos are loaded in the frontend shell yet.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <Alert variant="info" title="Backend integration pending">
              Live system health checks arrive in VF-023 after cookie authentication
              (VF-020–VF-022). No mock analytics or simulated channel counts are displayed.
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
              <CardTitle>Workspace Configuration</CardTitle>
              <Activity className="h-4 w-4 text-accent" aria-hidden="true" />
            </div>
            <CardDescription>Read-only runtime client settings.</CardDescription>
          </CardHeader>
          <CardContent>
            <dl className="space-y-3 text-xs">
              <div className="flex items-center justify-between gap-2 border-b border-border pb-2.5">
                <dt className="text-foreground-muted">API Base Path</dt>
                <dd className="font-mono font-medium text-foreground">{apiBaseUrl}</dd>
              </div>
              <div className="flex items-center justify-between gap-2 border-b border-border pb-2.5">
                <dt className="text-foreground-muted">Auth State</dt>
                <dd className="font-medium text-foreground-secondary">Pending VF-020</dd>
              </div>
              <div className="flex items-center justify-between gap-2">
                <dt className="text-foreground-muted">Credential Storage</dt>
                <dd className="font-medium text-foreground">HttpOnly cookies</dd>
              </div>
            </dl>
          </CardContent>
        </Card>
      </div>
    </PageContainer>
  );
}
