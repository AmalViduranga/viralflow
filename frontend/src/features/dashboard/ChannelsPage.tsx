import { Tv } from "lucide-react";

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

export function ChannelsPage() {
  return (
    <PageContainer
      title="Channels"
      description="Multi-channel editorial management launching with TwistLoop and extensible to additional independent channels."
      actions={<Badge variant="default">0 channels</Badge>}
    >
      <Card>
        <CardHeader>
          <div className="mb-1 inline-flex h-10 w-10 items-center justify-center rounded-xl bg-accent-surface text-accent">
            <Tv className="h-5 w-5" aria-hidden="true" />
          </div>
          <CardTitle>No channels configured yet</CardTitle>
          <CardDescription>
            Channel CRUD APIs and connected platform destinations (YouTube Shorts and Facebook
            Reels) are scheduled for upcoming backend and frontend milestones.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <Alert variant="info" title="Multi-channel isolation ready">
            Every future channel view will scope assets, schedules, and analytics by authenticated
            administrator ownership via the backend API.
          </Alert>
        </CardContent>
      </Card>
    </PageContainer>
  );
}
