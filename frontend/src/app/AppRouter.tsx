import { Navigate, Route, Routes } from "react-router";

import { ROUTES } from "@/app/routes";
import { AppShell, NotFoundPage } from "@/components/layout";
import { AuthGuardBoundary } from "@/features/auth/AuthGuardBoundary";
import { LoginPage } from "@/features/auth/LoginPage";
import { ChannelDetailPage } from "@/features/channels/ChannelDetailPage";
import { ChannelsPage } from "@/features/dashboard/ChannelsPage";
import { OverviewPage } from "@/features/dashboard/OverviewPage";
import { SessionsPage } from "@/features/settings/SessionsPage";
import { SettingsPage } from "@/features/settings/SettingsPage";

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
          <Route path={ROUTES.CHANNEL_DETAIL} element={<ChannelDetailPage />} />
          <Route path={ROUTES.SESSIONS} element={<SessionsPage />} />
          <Route path={ROUTES.SETTINGS} element={<SettingsPage />} />
        </Route>
      </Route>

      <Route path="*" element={<NotFoundPage />} />
    </Routes>
  );
}
