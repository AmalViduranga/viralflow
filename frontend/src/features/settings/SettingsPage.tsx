import { PageContainer } from "@/components/layout/PageContainer";
import {
  Alert,
  Badge,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  ThemeToggle,
} from "@/components/ui";
import { useTheme } from "@/hooks/useTheme";

export function SettingsPage() {
  const { theme } = useTheme();

  return (
    <PageContainer
      title="Settings"
      description="Workspace appearance preferences and upcoming administrator security controls."
    >
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Appearance</CardTitle>
            <CardDescription>
              Switch between ViralFlow Dark (default) and Light themes. Only UI preferences are
              stored locally.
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

        <Card>
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle>Security &amp; Credentials</CardTitle>
              <Badge variant="warning">Pending VF-024</Badge>
            </div>
            <CardDescription>
              Password changes and single-use MFA recovery code regeneration require strong
              reauthentication.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <Alert variant="info" title="Server-enforced security">
              Password change and recovery-code management interfaces will connect to{" "}
              <code>/api/v1/auth/password/change</code> and{" "}
              <code>/api/v1/auth/mfa/recovery-codes/regenerate</code> in VF-024.
            </Alert>
          </CardContent>
        </Card>
      </div>
    </PageContainer>
  );
}
