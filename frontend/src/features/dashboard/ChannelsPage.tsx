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
      description="Manage independent editorial brands and publishing destinations across YouTube Shorts and Facebook Reels."
      actions={<Badge variant="default">0 channels</Badge>}
    >
      <Card>
        <CardHeader>
          <div className="mb-1 inline-flex h-10 w-10 items-center justify-center rounded-xl bg-accent-surface text-accent">
            <Tv className="h-5 w-5" aria-hidden="true" />
          </div>
          <CardTitle>No channels configured yet</CardTitle>
          <CardDescription>
            Channel creation and connected platform destinations will become available once channel
            management is enabled.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <Alert variant="info" title="Multi-channel workspace ready">
            Each channel maintains isolated schedules, media assets, and publishing settings under
            your administrator account.
          </Alert>
        </CardContent>
      </Card>
    </PageContainer>
  );
}
