import {
  LayoutGrid,
  ListChecks,
  type LucideIcon,
  MonitorSmartphone,
  SlidersHorizontal,
  Tv,
} from "lucide-react";

export const ROUTES = {
  ROOT: "/",
  LOGIN: "/login",
  OVERVIEW: "/overview",
  CHANNELS: "/channels",
  CHANNEL_NEW: "/channels/new",
  CHANNEL_DETAIL: "/channels/:channelId",
  CHANNEL_EDIT: "/channels/:channelId/edit",
  JOBS: "/jobs",
  JOB_DETAIL: "/jobs/:jobId",
  SESSIONS: "/sessions",
  SETTINGS: "/settings",
} as const;

export function channelDetailPath(channelId: string): string {
  return `${ROUTES.CHANNELS}/${encodeURIComponent(channelId)}`;
}

export function channelEditPath(channelId: string): string {
  return `${ROUTES.CHANNELS}/${encodeURIComponent(channelId)}/edit`;
}

export function jobDetailPath(jobId: string): string {
  return `${ROUTES.JOBS}/${encodeURIComponent(jobId)}`;
}

export type AppRoutePath = (typeof ROUTES)[keyof typeof ROUTES];
export type NavGroupId = "workspace" | "account";

export interface NavItemConfig {
  readonly id: string;
  readonly label: string;
  readonly shortLabel: string;
  readonly path: AppRoutePath;
  readonly icon: LucideIcon;
  readonly group: NavGroupId;
  readonly mobilePrimary: boolean;
}

export interface NavGroupConfig {
  readonly id: NavGroupId;
  readonly label: string;
}

export const NAV_GROUPS: readonly NavGroupConfig[] = [
  { id: "workspace", label: "Workspace" },
  { id: "account", label: "Account" },
] as const;

export const NAV_ITEMS: readonly NavItemConfig[] = [
  {
    id: "overview",
    label: "Overview",
    shortLabel: "Overview",
    path: ROUTES.OVERVIEW,
    icon: LayoutGrid,
    group: "workspace",
    mobilePrimary: true,
  },
  {
    id: "channels",
    label: "Channels",
    shortLabel: "Channels",
    path: ROUTES.CHANNELS,
    icon: Tv,
    group: "workspace",
    mobilePrimary: true,
  },
  {
    id: "jobs",
    label: "Jobs",
    shortLabel: "Jobs",
    path: ROUTES.JOBS,
    icon: ListChecks,
    group: "workspace",
    mobilePrimary: true,
  },
  {
    id: "sessions",
    label: "Sessions",
    shortLabel: "Sessions",
    path: ROUTES.SESSIONS,
    icon: MonitorSmartphone,
    group: "account",
    mobilePrimary: false,
  },
  {
    id: "settings",
    label: "Settings",
    shortLabel: "Settings",
    path: ROUTES.SETTINGS,
    icon: SlidersHorizontal,
    group: "account",
    mobilePrimary: false,
  },
] as const;

export const MOBILE_PRIMARY_NAV_ITEMS: readonly NavItemConfig[] = NAV_ITEMS.filter(
  (item) => item.mobilePrimary,
);

export const MOBILE_SECONDARY_NAV_ITEMS: readonly NavItemConfig[] = NAV_ITEMS.filter(
  (item) => !item.mobilePrimary,
);

export function getNavItemsByGroup(group: NavGroupId): readonly NavItemConfig[] {
  return NAV_ITEMS.filter((item) => item.group === group);
}

export function getRouteTitle(pathname: string): string {
  const matched = NAV_ITEMS.find((item) => item.path === pathname);
  if (matched) {
    return matched.label;
  }
  if (pathname === ROUTES.CHANNEL_NEW) {
    return "Create channel";
  }
  if (pathname.startsWith(`${ROUTES.CHANNELS}/`) && pathname.endsWith("/edit")) {
    return "Edit channel";
  }
  if (pathname.startsWith(`${ROUTES.CHANNELS}/`)) {
    return "Channel details";
  }
  if (pathname.startsWith(`${ROUTES.JOBS}/`)) {
    return "Job details";
  }
  if (pathname === ROUTES.LOGIN) {
    return "Sign in";
  }
  return "Not found";
}
