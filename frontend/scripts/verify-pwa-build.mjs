import fs from "node:fs";
import path from "node:path";

const distDir = path.resolve("dist");

function assertCondition(condition, message) {
  if (!condition) {
    throw new Error(message);
  }
}

function readUtf8(relPath) {
  const fullPath = path.join(distDir, relPath);
  assertCondition(fs.existsSync(fullPath), `Missing built artifact: dist/${relPath}`);
  return fs.readFileSync(fullPath, "utf8");
}

function verifyPng(relPath) {
  const fullPath = path.join(distDir, relPath);
  assertCondition(fs.existsSync(fullPath), `Missing PNG icon: dist/${relPath}`);
  const buf = fs.readFileSync(fullPath);
  const isPng =
    buf.length >= 1000 && buf[0] === 0x89 && buf[1] === 0x50 && buf[2] === 0x4e && buf[3] === 0x47;
  assertCondition(isPng, `Invalid or truncated PNG icon: dist/${relPath} (${buf.length} bytes)`);
  return buf.length;
}

// 1. index.html metadata links
const indexHtml = readUtf8("index.html");
assertCondition(
  indexHtml.includes('rel="manifest"') && indexHtml.includes("/manifest.webmanifest"),
  "dist/index.html is missing the /manifest.webmanifest link.",
);
assertCondition(
  indexHtml.includes("/icons/apple-touch-icon.png"),
  "dist/index.html is missing the /icons/apple-touch-icon.png link.",
);

// 2. Web App Manifest
const manifest = JSON.parse(readUtf8("manifest.webmanifest"));
assertCondition(manifest.name === "ViralFlow", `Unexpected manifest name: ${manifest.name}`);
assertCondition(
  manifest.display === "standalone",
  `Unexpected manifest display: ${manifest.display}`,
);
assertCondition(
  manifest.start_url === "/overview",
  `Unexpected manifest start_url: ${manifest.start_url}`,
);
assertCondition(manifest.scope === "/", `Unexpected manifest scope: ${manifest.scope}`);
assertCondition(
  Array.isArray(manifest.icons) && manifest.icons.length >= 4,
  "Manifest must declare at least 4 PNG icons (standard and maskable).",
);

for (const icon of manifest.icons) {
  assertCondition(
    typeof icon.src === "string" && icon.src.startsWith("/"),
    `Manifest icon src must be root-relative: ${JSON.stringify(icon)}`,
  );
  verifyPng(icon.src.replace(/^\//, ""));
}

// 3. Required PNG icon suite
const requiredIcons = [
  "icons/icon-192.png",
  "icons/icon-512.png",
  "icons/icon-maskable-192.png",
  "icons/icon-maskable-512.png",
  "icons/apple-touch-icon.png",
];
for (const iconPath of requiredIcons) {
  verifyPng(iconPath);
}

// 4. Offline fallback page
const offlineHtml = readUtf8("offline.html");
assertCondition(
  offlineHtml.includes("You are currently offline") &&
    offlineHtml.includes("never cached for offline"),
  "dist/offline.html is missing required offline security notice.",
);

// 5. Versioned static-only Service Worker
const swSource = readUtf8("sw.js");
assertCondition(
  !swSource.includes("__VF_SW_CACHE_VERSION__"),
  "dist/sw.js still contains unreplaced __VF_SW_CACHE_VERSION__ placeholder.",
);
const versionMatch = swSource.match(/const CACHE_VERSION = "(v-[a-f0-9]{12})";/);
assertCondition(
  versionMatch !== null,
  "dist/sw.js does not contain a valid stamped SHA-256 CACHE_VERSION.",
);
assertCondition(
  swSource.includes('request.method !== "GET"') &&
    swSource.includes('normalized.startsWith("/api/")') &&
    swSource.includes('cacheControl.includes("no-store")') &&
    swSource.includes("caches.delete(key)") &&
    swSource.includes('event.data.type === "SKIP_WAITING"') &&
    !swSource.includes("cache.addAll"),
  "dist/sw.js failed required security and cache-hygiene assertions.",
);

// 6. Hashed production assets
const assetsDir = path.join(distDir, "assets");
assertCondition(fs.existsSync(assetsDir), "Missing dist/assets directory.");
const assetFiles = fs.readdirSync(assetsDir);
assertCondition(
  assetFiles.some((f) => f.endsWith(".js")),
  "No built JavaScript bundle found in dist/assets.",
);
assertCondition(
  assetFiles.some((f) => f.endsWith(".css")),
  "No built CSS bundle found in dist/assets.",
);

console.log(
  `PWA build artifacts verified: manifest OK, ${requiredIcons.length} PNG icons OK, offline.html OK, sw.js (${versionMatch[1]}) OK.`,
);
