import { ArrowLeft, Compass } from "lucide-react";
import { Link } from "react-router";

import { ROUTES } from "@/app/routes";
import { Badge, Card, CardContent, CardHeader } from "@/components/ui";

export function NotFoundPage() {
  return (
    <main className="flex min-h-screen items-center justify-center bg-background px-4 py-12 text-foreground">
      <Card className="w-full max-w-md">
        <CardHeader>
          <div className="mb-2 flex items-center justify-between">
            <span className="inline-flex h-10 w-10 items-center justify-center rounded-xl bg-accent-surface text-accent">
              <Compass className="h-5 w-5" aria-hidden="true" />
            </span>
            <Badge variant="outline">404</Badge>
          </div>
          <h1 className="font-display text-xl font-semibold tracking-tight text-foreground">
            Page not found
          </h1>
        </CardHeader>
        <CardContent className="space-y-4">
          <p className="text-sm leading-relaxed text-foreground-secondary">
            The requested route does not exist in the ViralFlow admin workspace.
          </p>
          <Link
            to={ROUTES.OVERVIEW}
            className="inline-flex min-h-[44px] items-center gap-2 rounded-lg bg-primary px-4 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)] focus-visible:ring-offset-2 focus-visible:ring-offset-card"
          >
            <ArrowLeft className="h-4 w-4" aria-hidden="true" />
            <span>Back to overview</span>
          </Link>
        </CardContent>
      </Card>
    </main>
  );
}
