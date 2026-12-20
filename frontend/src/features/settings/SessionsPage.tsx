import { MonitorSmartphone } from "lucide-react";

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

export function SessionsPage() {
  const { session } = useAuth();

  return (
    <PageContainer
      title="Sessions"
      description="Review active desktop and mobile administrator sessions, revoke individual devices, or sign out everywhere."
      actions={<Badge variant="success">Active</Badge>}
    >
      <Card>
        <CardHeader>
          <div className="mb-1 inline-flex h-10 w-10 items-center justify-center rounded-xl bg-accent-surface text-accent">
            <MonitorSmartphone className="h-5 w-5" aria-hidden="true" />
          </div>
          <CardTitle>Current device session</CardTitle>
          <CardDescription>
            Signed in from {session?.device_label ?? "this browser"}. Full multi-device session
            management and remote revocation controls will appear here shortly.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <Alert variant="info" title="Multi-device access">
            ViralFlow supports up to 10 simultaneous desktop and mobile sessions with automatic
            inactivity expiration.
          </Alert>
        </CardContent>
      </Card>
    </PageContainer>
  );
}
