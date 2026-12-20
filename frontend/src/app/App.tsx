import { ShieldCheck, Sparkles } from "lucide-react";

import {
  Alert,
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
  Input,
  Logo,
  Skeleton,
  ThemeToggle,
} from "@/components/ui";
import { useTheme } from "@/hooks/useTheme";
import { getFrontendConfig } from "@/lib/env";

export function App() {
  const { apiBaseUrl } = getFrontendConfig();
  const { theme } = useTheme();

  return (
    <div className="min-h-screen bg-background text-foreground">
      <header className="border-b border-border bg-sidebar/90 backdrop-blur-sm">
        <div className="mx-auto flex w-full max-w-5xl items-center justify-between gap-4 px-4 py-3.5 sm:px-6">
          <div className="flex min-w-0 items-center gap-3">
            <Logo variant="wordmark" size="md" />
            <Badge variant="accent" className="hidden sm:inline-flex">
              Design System V1
            </Badge>
          </div>
          <div className="flex items-center gap-2">
            <Badge variant="outline" className="capitalize">
              {theme} mode
            </Badge>
            <ThemeToggle showLabel />
          </div>
        </div>
      </header>

      <main className="mx-auto flex w-full max-w-5xl flex-col gap-6 px-4 py-8 sm:px-6 sm:py-10">
        <section
          aria-labelledby="viralflow-hero-heading"
          className="rounded-2xl border border-border bg-card p-6 shadow-[var(--vf-shadow-glow)] sm:p-8"
        >
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="accent">
              <Sparkles className="h-3 w-3" aria-hidden="true" />
              VF-018 Brand &amp; Theme Foundation
            </Badge>
            <Badge variant="success">WCAG AA Contrast</Badge>
          </div>

          <h1
            id="viralflow-hero-heading"
            className="mt-4 font-display text-2xl font-semibold tracking-tight text-foreground sm:text-3xl"
          >
            ViralFlow Admin Design System
          </h1>
          <p className="mt-2 max-w-2xl text-sm leading-relaxed text-foreground-secondary sm:text-base">
            Branded frontend foundation featuring Graphite Black, Soft White, and Electric Violet
            semantic tokens, self-hosted Inter and Space Grotesk typography, dark-default theme
            persistence, and accessible UI primitives.
          </p>

          <dl className="mt-6 grid grid-cols-1 gap-3 rounded-xl border border-border bg-surface-secondary p-4 text-xs sm:grid-cols-3">
            <div className="space-y-1">
              <dt className="text-foreground-muted">API Base Path</dt>
              <dd className="font-mono font-medium text-foreground">{apiBaseUrl}</dd>
            </div>
            <div className="space-y-1">
              <dt className="text-foreground-muted">Active Theme</dt>
              <dd className="font-medium capitalize text-foreground">{theme}</dd>
            </div>
            <div className="space-y-1">
              <dt className="text-foreground-muted">Auth Storage Policy</dt>
              <dd className="font-medium text-foreground">HttpOnly cookies only</dd>
            </div>
          </dl>
        </section>

        <div className="grid grid-cols-1 gap-6 md:grid-cols-2">
          <Card>
            <CardHeader>
              <CardTitle>Interactive Primitives</CardTitle>
              <CardDescription>
                Core button, input, and badge states calibrated for dark and light themes.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-5">
              <div className="flex flex-wrap gap-2">
                <Button variant="primary">Primary Action</Button>
                <Button variant="secondary">Secondary</Button>
                <Button variant="outline">Outline</Button>
                <Button variant="ghost">Ghost</Button>
                <Button variant="destructive">Revoke</Button>
              </div>

              <Input
                label="Channel Identifier Preview"
                placeholder="twistloop"
                hint="Read-only preview field; backend forms arrive in VF-021."
                readOnly
                value="twistloop"
              />

              <div className="flex flex-wrap gap-2">
                <Badge variant="default">Neutral</Badge>
                <Badge variant="accent">Electric Violet</Badge>
                <Badge variant="success">Ready</Badge>
                <Badge variant="warning">Pending</Badge>
                <Badge variant="error">Blocked</Badge>
                <Badge variant="info">Info</Badge>
              </div>
            </CardContent>
            <CardFooter>
              <span className="text-xs text-foreground-muted">
                Keyboard focus rings use semantic accent contrast.
              </span>
            </CardFooter>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle>Status &amp; Loading Feedback</CardTitle>
              <CardDescription>
                Accessible alert landmarks and reduced-motion-aware loading skeletons.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
              <Alert variant="info" title="Navigation & Auth Pending">
                Dashboard navigation (VF-019) and cookie-backed authentication flows (VF-020–VF-021)
                will compose these primitives next.
              </Alert>
              <Alert variant="success" title="Self-Hosted Typography">
                Inter and Space Grotesk are bundled locally with zero runtime external font calls.
              </Alert>
              <Alert variant="warning" title="No Credentials in Storage">
                Only the UI theme preference is persisted in localStorage; authentication remains
                strictly server-side HttpOnly cookies.
              </Alert>

              <div className="space-y-2 rounded-xl border border-border bg-surface-secondary/60 p-3.5">
                <div className="flex items-center gap-2 text-xs text-foreground-muted">
                  <ShieldCheck className="h-3.5 w-3.5 text-accent" aria-hidden="true" />
                  <span>Skeleton Preview (respects prefers-reduced-motion)</span>
                </div>
                <Skeleton className="h-3.5 w-3/4" />
                <Skeleton className="h-3.5 w-1/2" />
              </div>
            </CardContent>
          </Card>
        </div>
      </main>
    </div>
  );
}

export default App;
