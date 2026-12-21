export const PWA_PRECACHE_PATHS: readonly string[] = [
  "/offline.html",
  "/manifest.webmanifest",
  "/favicon.svg",
  "/icons/icon-192.png",
  "/icons/icon-512.png",
  "/icons/icon-maskable-192.png",
  "/icons/icon-maskable-512.png",
  "/icons/apple-touch-icon.png",
];

const ALLOWLISTED_EXACT_PATHS = new Set<string>(PWA_PRECACHE_PATHS);
const STATIC_ASSET_EXT_PATTERN = /^\/assets\/[A-Za-z0-9._-]+\.(?:js|css|woff2|svg|png)$/;

export function isForbiddenCachePath(pathname: string): boolean {
  const normalized = pathname.toLowerCase();
  return (
    normalized === "/api" ||
    normalized.startsWith("/api/") ||
    normalized === "/health" ||
    normalized.startsWith("/health/") ||
    normalized === "/ready" ||
    normalized.startsWith("/ready/")
  );
}

export function isAllowlistedStaticAssetUrl(rawUrl: string, origin: string): boolean {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl, origin);
  } catch {
    return false;
  }

  if (parsed.origin !== origin || parsed.search !== "") {
    return false;
  }

  if (
    rawUrl.includes("..") ||
    parsed.pathname.includes("..") ||
    isForbiddenCachePath(parsed.pathname)
  ) {
    return false;
  }

  return (
    ALLOWLISTED_EXACT_PATHS.has(parsed.pathname) || STATIC_ASSET_EXT_PATTERN.test(parsed.pathname)
  );
}

/**
 * Routes where interactive security/authentication workflows occur (login, MFA,
 * password changes, and one-time recovery-code regeneration/acknowledgment).
 * PWA update prompts must never interrupt users on these routes.
 */
export function isSensitiveUpdateRoute(pathname: string): boolean {
  const normalized = pathname.toLowerCase();
  return (
    normalized === "/login" ||
    normalized.startsWith("/login/") ||
    normalized === "/settings" ||
    normalized.startsWith("/settings/")
  );
}

export interface CacheableResponseMeta {
  status: number;
  type: string;
  cacheControl?: string | null;
  contentType?: string | null;
  hasSetCookie?: boolean;
  pathname: string;
}

export function isSafeStaticCacheResponse(meta: CacheableResponseMeta): boolean {
  if (meta.status !== 200 || meta.type !== "basic") {
    return false;
  }
  const cc = (meta.cacheControl ?? "").toLowerCase();
  if (cc.includes("no-store") || cc.includes("private")) {
    return false;
  }
  if (meta.hasSetCookie) {
    return false;
  }
  const ct = (meta.contentType ?? "").toLowerCase();
  if (ct.includes("application/json")) {
    return false;
  }
  if (ct.includes("text/html") && meta.pathname !== "/offline.html") {
    return false;
  }
  return true;
}

export type InstallPlatform = "ios-safari" | "android-chromium" | "desktop-chromium" | "other";

export function detectInstallPlatform(
  userAgent: string = typeof navigator !== "undefined" ? navigator.userAgent : "",
  maxTouchPoints: number = typeof navigator !== "undefined" ? navigator.maxTouchPoints : 0,
): InstallPlatform {
  const ua = userAgent.toLowerCase();
  const isIos = /iphone|ipad|ipod/.test(ua) || (ua.includes("macintosh") && maxTouchPoints > 1);
  if (isIos) {
    return "ios-safari";
  }
  if (ua.includes("android") && (ua.includes("chrome") || ua.includes("edg"))) {
    return "android-chromium";
  }
  if (ua.includes("chrome") || ua.includes("edg")) {
    return "desktop-chromium";
  }
  return "other";
}

export function isStandaloneDisplayMode(): boolean {
  if (typeof window === "undefined") {
    return false;
  }
  const mediaStandalone =
    typeof window.matchMedia === "function" &&
    window.matchMedia("(display-mode: standalone)").matches;
  const iosStandalone = Boolean(
    (window.navigator as Navigator & { standalone?: boolean }).standalone,
  );
  return mediaStandalone || iosStandalone;
}
