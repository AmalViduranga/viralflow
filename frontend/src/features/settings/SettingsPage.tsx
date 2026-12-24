import { ShieldCheck, UserCheck } from "lucide-react";

import { PageContainer } from "@/components/layout/PageContainer";
import {
  Badge,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  ThemeToggle,
} from "@/components/ui";
import { InstallAppCard } from "@/features/pwa/InstallAppCard";
import { PasswordChangeForm } from "@/features/settings/PasswordChangeForm";
import { RecoveryCodeManager } from "@/features/settings/RecoveryCodeManager";
import { useAuth } from "@/hooks/useAuth";
import { useTheme } from "@/hooks/useTheme";

function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) return "Not recorded";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return "Not recorded";
  return new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(parsed);
}

export function SettingsPage() {
  const { theme } = useTheme();
  const { user } = useAuth();

  return (
    <PageContainer
      title="Settings"
      description="Manage workspace appearance, administrator security credentials, and MFA recovery codes."
    >
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <div>
                <CardTitle>Administrator Profile</CardTitle>
                <CardDescription>
                  Read-only single-administrator identity and MFA status.
                </CardDescription>
              </div>
              <UserCheck className="h-5 w-5 shrink-0 text-accent" aria-hidden="true" />
            </div>
          </CardHeader>
          <CardContent>
            <dl className="space-y-2.5 text-xs">
              <div className="flex items-center justify-between gap-3 border-b border-border pb-2.5">
                <dt className="text-foreground-muted">Email</dt>
                <dd className="truncate font-medium text-foreground">
                  {user?.email ?? "Administrator"}
                </dd>
              </div>
              <div className="flex items-center justify-between gap-3 border-b border-border pb-2.5">
                <dt className="text-foreground-muted">Account status</dt>
                <dd>
                  <Badge variant={user?.is_active ? "success" : "warning"}>
                    {user?.is_active ? "Active" : "Inactive"}
                  </Badge>
                </dd>
              </div>
              <div className="flex items-center justify-between gap-3 border-b border-border pb-2.5">
                <dt className="text-foreground-muted">Two-factor authentication</dt>
                <dd className="inline-flex items-center gap-1.5">
                  <ShieldCheck
                    className="h-3.5 w-3.5 text-[var(--vf-success-fg)]"
                    aria-hidden="true"
                  />
                  <span className="font-medium text-foreground">
                    {user?.mfa_enabled ? "Enabled (TOTP)" : "Enrollment required"}
                  </span>
                </dd>
              </div>
              <div className="flex items-center justify-between gap-3 border-b border-border pb-2.5">
                <dt className="text-foreground-muted">Unused recovery codes</dt>
                <dd className="font-medium text-foreground">
                  {user?.remaining_recovery_codes ?? 0}
                </dd>
              </div>
              <div className="flex items-center justify-between gap-3">
                <dt className="text-foreground-muted">Last sign-in</dt>
                <dd className="font-medium text-foreground">
                  {formatTimestamp(user?.last_login_at)}
                </dd>
              </div>
            </dl>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Appearance</CardTitle>
            <CardDescription>
              Switch between ViralFlow Dark and Light themes. Only display preferences are saved on
              this device.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <div className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-border bg-surface-secondary p-4">
              <div>
                <p className="text-sm font-medium text-foreground">Active Theme</p>
                <p className="text-xs capitalize text-foreground-muted">{theme} mode</p>
              </div>
              <ThemeToggle showLabel />
            </div>
          </CardContent>
        </Card>
      </div>

      <InstallAppCard />

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        <PasswordChangeForm />
        <RecoveryCodeManager />
      </div>
    </PageContainer>
  );
}
