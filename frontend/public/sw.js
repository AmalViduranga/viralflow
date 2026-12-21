/**
 * ViralFlow Secure Static-Only Service Worker (Production Only).
 *
 * Security policy:
 * - Caches ONLY explicitly allowlisted public static assets (brand icons,
 *   manifest, hashed /assets/* JS/CSS/font bundles, and /offline.html).
 * - NEVER caches or intercepts /api/*, /health, /ready, non-GET requests,
 *   cross-origin requests, Cache-Control: no-store/private responses,
 *   JSON responses, Set-Cookie responses, or authenticated HTML pages.
 * - Never queues authentication mutations or performs background sync.
 * - Waits for explicit client SKIP_WAITING message before activating updates.
 */

const CACHE_PREFIX = "viralflow-static-";
const CACHE_VERSION = "__VF_SW_CACHE_VERSION__";
const CACHE_NAME = CACHE_PREFIX + CACHE_VERSION;

const OFFLINE_FALLBACK_URL = "/offline.html";
const PRECACHE_URLS = [
  OFFLINE_FALLBACK_URL,
  "/manifest.webmanifest",
  "/favicon.svg",
  "/icons/icon-192.png",
  "/icons/icon-512.png",
  "/icons/icon-maskable-192.png",
  "/icons/icon-maskable-512.png",
  "/icons/apple-touch-icon.png",
];

const ALLOWLISTED_EXACT_PATHS = new Set(PRECACHE_URLS);
const STATIC_ASSET_EXT_PATTERN = /^\/assets\/[A-Za-z0-9._-]+\.(?:js|css|woff2|svg|png)$/;

function isForbiddenPath(pathname) {
  return (
    pathname === "/api" ||
    pathname.startsWith("/api/") ||
    pathname === "/health" ||
    pathname.startsWith("/health/") ||
    pathname === "/ready" ||
    pathname.startsWith("/ready/")
  );
}

function isAllowlistedStaticUrl(url) {
  if (url.origin !== self.location.origin) {
    return false;
  }
  if (url.search !== "") {
    return false;
  }
  if (isForbiddenPath(url.pathname)) {
    return false;
  }
  return ALLOWLISTED_EXACT_PATHS.has(url.pathname) || STATIC_ASSET_EXT_PATTERN.test(url.pathname);
}

function isSafeToCacheResponse(response, pathname) {
  if (!response || response.status !== 200 || response.type !== "basic") {
    return false;
  }
  const cacheControl = (response.headers.get("cache-control") || "").toLowerCase();
  if (cacheControl.includes("no-store") || cacheControl.includes("private")) {
    return false;
  }
  if (response.headers.has("set-cookie")) {
    return false;
  }
  const contentType = (response.headers.get("content-type") || "").toLowerCase();
  if (contentType.includes("application/json")) {
    return false;
  }
  if (contentType.includes("text/html") && pathname !== OFFLINE_FALLBACK_URL) {
    return false;
  }
  return true;
}

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE_NAME).then((cache) => cache.addAll(PRECACHE_URLS)));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => key.startsWith(CACHE_PREFIX) && key !== CACHE_NAME)
            .map((key) => caches.delete(key)),
        ),
      )
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("message", (event) => {
  if (event.data && event.data.type === "SKIP_WAITING") {
    self.skipWaiting();
  }
});

self.addEventListener("fetch", (event) => {
  const request = event.request;

  // Never intercept or queue state-changing or non-GET requests.
  if (request.method !== "GET") {
    return;
  }

  let url;
  try {
    url = new URL(request.url);
  } catch {
    return;
  }

  // Strictly ignore cross-origin requests and API/health endpoints (pass directly to network).
  if (url.origin !== self.location.origin || isForbiddenPath(url.pathname)) {
    return;
  }

  // Navigation requests: network-only (never cache HTML); serve static non-sensitive offline fallback on network failure.
  if (request.mode === "navigate") {
    event.respondWith(
      fetch(request).catch(async () => {
        const fallback = await caches.match(OFFLINE_FALLBACK_URL);
        if (fallback) {
          return fallback;
        }
        return new Response("Offline", {
          status: 503,
          headers: { "Content-Type": "text/plain; charset=utf-8" },
        });
      }),
    );
    return;
  }

  // Only handle explicitly allowlisted static assets; everything else bypasses the service worker.
  if (!isAllowlistedStaticUrl(url)) {
    return;
  }

  event.respondWith(
    caches.open(CACHE_NAME).then(async (cache) => {
      const cached = await cache.match(request);
      if (cached) {
        return cached;
      }

      const networkResponse = await fetch(request);
      if (isSafeToCacheResponse(networkResponse, url.pathname)) {
        await cache.put(request, networkResponse.clone());
      }
      return networkResponse;
    }),
  );
});
