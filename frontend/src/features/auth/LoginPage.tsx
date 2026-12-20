import { ArrowLeft, Lock } from "lucide-react";
import { Link } from "react-router";

import { ROUTES } from "@/app/routes";
import {
  Alert,
  Badge,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  Logo,
  ThemeToggle,
} from "@/components/ui";

export function LoginPage() {
  return (
    <div className="grid min-h-screen grid-cols-1 bg-background text-foreground lg:grid-cols-2">
      <section
        aria-label="ViralFlow brand introduction"
        className="relative hidden flex-col justify-between overflow-hidden border-r border-border bg-gradient-to-br from-[#211635] via-[#17122B] to-[#0E0E13] p-12 text-[#F3F3FA] lg:flex"
      >
        <Logo variant="wordmark" size="lg" />
        <div className="max-w-md space-y-4">
          <Badge variant="accent">Private Administrator Studio</Badge>
          <h2 className="font-display text-4xl font-semibold leading-tight tracking-tight text-white">
            One studio. <span className="text-[#B89AFF]">Every short.</span>
          </h2>
          <p className="text-sm leading-relaxed text-[#C9BEDF]">
            Manage editorial channels, publishing schedules, and automated video operations from a
            single hardened workspace.
          </p>
        </div>
        <p className="text-xs text-[#A0A0B2]">
          Protected by Argon2id, mandatory TOTP MFA, and server-side HttpOnly sessions.
        </p>
      </section>

      <div className="flex flex-col px-4 py-6 sm:px-8">
        <header className="mx-auto flex w-full max-w-md items-center justify-between gap-3">
          <Link
            to={ROUTES.OVERVIEW}
            className="inline-flex min-h-[44px] items-center gap-2 rounded-lg px-2 text-xs font-medium text-foreground-secondary transition-colors hover:bg-surface-secondary hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--vf-focus-ring)]"
          >
            <ArrowLeft className="h-4 w-4" aria-hidden="true" />
            <span>Back to workspace shell</span>
          </Link>
          <ThemeToggle />
        </header>

        <main className="mx-auto flex w-full max-w-md flex-1 flex-col justify-center py-10">
          <div className="mb-6 lg:hidden">
            <Logo variant="wordmark" size="md" />
          </div>

          <Card>
            <CardHeader>
              <div className="mb-2 flex items-center justify-between">
                <span className="inline-flex h-10 w-10 items-center justify-center rounded-xl bg-accent-surface text-accent">
                  <Lock className="h-5 w-5" aria-hidden="true" />
                </span>
                <Badge variant="warning">Auth UI Pending</Badge>
              </div>
              <h1 className="font-display text-2xl font-semibold tracking-tight text-foreground">
                Sign in to ViralFlow
              </h1>
              <CardDescription>
                Standalone authentication route outside the admin shell.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <Alert variant="info" title="Sign-in & MFA arrive in VF-020 / VF-021">
                Password login, mandatory TOTP enrollment, verification, and single-use recovery
                code forms will connect to <code>/api/v1/auth/*</code> without storing credentials
                in browser storage.
              </Alert>
            </CardContent>
          </Card>
        </main>
      </div>
    </div>
  );
}
