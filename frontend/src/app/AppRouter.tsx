import { lazy, Suspense } from "react";
import { Navigate, Route, Routes } from "react-router";

import { ROUTES } from "@/app/routes";
import { AppShell, NotFoundPage } from "@/components/layout";
import { PageContainer } from "@/components/layout/PageContainer";
import { Skeleton } from "@/components/ui";
import { AuthGuardBoundary } from "@/features/auth/AuthGuardBoundary";
import { LoginPage } from "@/features/auth/LoginPage";
import { ChannelsPage } from "@/features/dashboard/ChannelsPage";
import { OverviewPage } from "@/features/dashboard/OverviewPage";
import { SessionsPage } from "@/features/settings/SessionsPage";
import { SettingsPage } from "@/features/settings/SettingsPage";

// Route-level code splitting keeps heavy channel creation/editing forms, detail
// views, and jobs monitoring modules out of the initial login and overview bundles.
const ChannelDetailPage = lazy(() =>
  import("@/features/channels/ChannelDetailPage").then((mod) => ({
    default: mod.ChannelDetailPage,
  })),
);
const ChannelWizardPage = lazy(() =>
  import("@/features/channels/wizard/ChannelWizardPage").then((mod) => ({
    default: mod.ChannelWizardPage,
  })),
);
const JobsDashboardPage = lazy(() =>
  import("@/features/jobs/JobsDashboardPage").then((mod) => ({
    default: mod.JobsDashboardPage,
  })),
);
const JobDetailPage = lazy(() =>
  import("@/features/jobs/JobDetailPage").then((mod) => ({
    default: mod.JobDetailPage,
  })),
);

function RouteLoadingFallback() {
  return (
    <PageContainer title="Loading workspace" description="Preparing workspace view.">
      <div className="space-y-4" aria-busy="true">
        <Skeleton className="h-24 w-full rounded-2xl" />
        <Skeleton className="h-56 w-full rounded-2xl" />
      </div>
    </PageContainer>
  );
}

export function AppRoutes() {
  return (
    <Routes>
      {/* Standalone authentication route intentionally outside the admin shell */}
      <Route path={ROUTES.LOGIN} element={<LoginPage />} />

      {/* Admin shell routes protected by cookie-backed authentication guard */}
      <Route element={<AuthGuardBoundary />}>
        <Route path={ROUTES.ROOT} element={<Navigate to={ROUTES.OVERVIEW} replace />} />
        <Route element={<AppShell />}>
          <Route path={ROUTES.OVERVIEW} element={<OverviewPage />} />
          <Route path={ROUTES.CHANNELS} element={<ChannelsPage />} />
          <Route
            path={ROUTES.CHANNEL_NEW}
            element={
              <Suspense fallback={<RouteLoadingFallback />}>
                <ChannelWizardPage />
              </Suspense>
            }
          />
          <Route
            path={ROUTES.CHANNEL_DETAIL}
            element={
              <Suspense fallback={<RouteLoadingFallback />}>
                <ChannelDetailPage />
              </Suspense>
            }
          />
          <Route
            path={ROUTES.CHANNEL_EDIT}
            element={
              <Suspense fallback={<RouteLoadingFallback />}>
                <ChannelWizardPage />
              </Suspense>
            }
          />
          <Route
            path={ROUTES.JOBS}
            element={
              <Suspense fallback={<RouteLoadingFallback />}>
                <JobsDashboardPage />
              </Suspense>
            }
          />
          <Route
            path={ROUTES.JOB_DETAIL}
            element={
              <Suspense fallback={<RouteLoadingFallback />}>
                <JobDetailPage />
              </Suspense>
            }
          />
          <Route path={ROUTES.SESSIONS} element={<SessionsPage />} />
          <Route path={ROUTES.SETTINGS} element={<SettingsPage />} />
        </Route>
      </Route>

      <Route path="*" element={<NotFoundPage />} />
    </Routes>
  );
}
