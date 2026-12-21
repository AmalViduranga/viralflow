import { createContext } from "react";

import type { InstallPlatform } from "@/lib/pwaPolicy";

export interface BeforeInstallPromptEvent extends Event {
  readonly platforms: readonly string[];
  readonly userChoice: Promise<{ outcome: "accepted" | "dismissed"; platform: string }>;
  prompt: () => Promise<void>;
}

export interface PwaContextValue {
  isInstalled: boolean;
  canPromptInstall: boolean;
  installPlatform: InstallPlatform;
  isPromptingInstall: boolean;
  installOutcome: "accepted" | "dismissed" | null;
  promptInstall: () => Promise<"accepted" | "dismissed" | "unavailable">;
  updateAvailable: boolean;
  isApplyingUpdate: boolean;
  applyUpdate: () => void;
  dismissUpdate: () => void;
  isSensitiveFlowActive: boolean;
  registerSensitiveFlow: () => () => void;
  isOnline: boolean;
  justReconnected: boolean;
}

export const PwaContext = createContext<PwaContextValue | null>(null);
