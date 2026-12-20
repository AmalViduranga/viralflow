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
      description="Customize workspace appearance and manage administrator security controls."
    >
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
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

        <Card>
          <CardHeader>
            <div className="flex items-center justify-between gap-2">
              <CardTitle>Security &amp; Credentials</CardTitle>
              <Badge variant="default">Managed</Badge>
            </div>
            <CardDescription>
              Password updates and single-use recovery code regeneration require fresh two-factor
              verification.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <Alert variant="info" title="Account security controls">
              Password change and recovery code management tools will become available here soon.
            </Alert>
          </CardContent>
        </Card>
      </div>
    </PageContainer>
  );
}
