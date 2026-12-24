import { CheckCircle2, Download, Share, Smartphone } from "lucide-react";

import {
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui";
import { usePwa } from "@/hooks/usePwa";
import type { InstallPlatform } from "@/lib/pwaPolicy";

function getManualInstallGuidance(platform: InstallPlatform): {
  heading: string;
  steps: string;
} {
  switch (platform) {
    case "ios-safari":
      return {
        heading: "Install on iPhone or iPad (Safari)",
        steps:
          'Tap the Share button in Safari, scroll down, and choose "Add to Home Screen" to launch ViralFlow in standalone mode.',
      };
    case "android-chromium":
      return {
        heading: "Install on Android",
        steps:
          'Open the browser menu (⋮) and choose "Install app" or "Add to Home screen" for quick standalone monitoring.',
      };
    case "desktop-chromium":
      return {
        heading: "Install on Desktop (Chrome or Edge)",
        steps:
          'Click the install icon in the address bar or open the browser menu and select "Install ViralFlow".',
      };
    default:
      return {
        heading: "Install as a Web App",
        steps:
          "Use your browser's install or Add to Home Screen option over HTTPS to run ViralFlow in its own window.",
      };
  }
}

export function InstallAppCard() {
  const {
    isInstalled,
    canPromptInstall,
    installPlatform,
    isPromptingInstall,
    installOutcome,
    promptInstall,
  } = usePwa();

  const guidance = getManualInstallGuidance(installPlatform);

  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <CardTitle>App Installation</CardTitle>
            <CardDescription>
              Install ViralFlow on your home screen or desktop for faster monitoring with full
              cookie-backed security.
            </CardDescription>
          </div>
          {isInstalled ? (
            <Badge variant="success">Installed</Badge>
          ) : (
            <Badge variant="accent">Web App</Badge>
          )}
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        {isInstalled ? (
          <div className="flex items-start gap-3 rounded-xl border border-border bg-surface-secondary p-4">
            <CheckCircle2
              className="mt-0.5 h-5 w-5 shrink-0 text-[var(--vf-success-fg)]"
              aria-hidden="true"
            />
            <div className="space-y-1">
              <p className="text-sm font-medium text-foreground">Running as an installed app</p>
              <p className="text-xs leading-relaxed text-foreground-secondary">
                ViralFlow is installed in standalone mode. Session cookies, MFA protection, and
                server-side authentication remain strictly enforced on every launch.
              </p>
            </div>
          </div>
        ) : canPromptInstall ? (
          <div className="flex flex-col justify-between gap-4 rounded-xl border border-border bg-surface-secondary p-4 sm:flex-row sm:items-center">
            <div className="flex items-start gap-3">
              <span className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-accent-surface text-accent">
                <Smartphone className="h-4 w-4" aria-hidden="true" />
              </span>
              <div className="space-y-0.5">
                <p className="text-sm font-medium text-foreground">Install ViralFlow</p>
                <p className="text-xs text-foreground-secondary">
                  Launch directly from your home screen or taskbar without browser chrome.
                </p>
              </div>
            </div>
            <Button
              type="button"
              disabled={isPromptingInstall}
              onClick={() => {
                void promptInstall();
              }}
              className="min-h-[44px] shrink-0"
            >
              <Download className="h-4 w-4" aria-hidden="true" />
              <span>{isPromptingInstall ? "Opening prompt…" : "Install ViralFlow"}</span>
            </Button>
          </div>
        ) : (
          <div className="flex items-start gap-3 rounded-xl border border-border bg-surface-secondary p-4">
            <span className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-accent-surface text-accent">
              {installPlatform === "ios-safari" ? (
                <Share className="h-4 w-4" aria-hidden="true" />
              ) : (
                <Smartphone className="h-4 w-4" aria-hidden="true" />
              )}
            </span>
            <div className="space-y-1">
              <p className="text-sm font-medium text-foreground">{guidance.heading}</p>
              <p className="text-xs leading-relaxed text-foreground-secondary">{guidance.steps}</p>
              {installOutcome === "dismissed" && (
                <p className="text-[11px] text-foreground-muted">
                  Install prompt was dismissed. You can still install anytime from your browser
                  menu.
                </p>
              )}
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
