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

export function SessionsPage() {
  return (
    <PageContainer
      title="Sessions"
      description="Review active desktop and mobile administrator sessions, revoke individual devices, or sign out everywhere."
      actions={<Badge variant="warning">Auth pending</Badge>}
    >
      <Card>
        <CardHeader>
          <div className="mb-1 inline-flex h-10 w-10 items-center justify-center rounded-xl bg-accent-surface text-accent">
            <MonitorSmartphone className="h-5 w-5" aria-hidden="true" />
          </div>
          <CardTitle>No active session loaded</CardTitle>
          <CardDescription>
            Multi-device session listing and remote device revocation will connect to{" "}
            <code>/api/v1/auth/sessions</code> in VF-024.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <Alert variant="info" title="Independent desktop & mobile access">
            Up to 10 concurrent sessions with 30-minute idle and 24-hour absolute server-enforced
            lifetimes are supported by the backend.
          </Alert>
        </CardContent>
      </Card>
    </PageContainer>
  );
}
