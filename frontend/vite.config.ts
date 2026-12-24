/// <reference types="vitest/config" />
import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, URL } from "node:url";

import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, type Plugin } from "vite";

const BACKEND_DEV_ORIGIN = "http://127.0.0.1:8000";

/**
 * Stamp a deterministic content-based cache version into `dist/sw.js` at build time
 * so every production bundle safely rotates and cleans up stale static caches.
 */
function pwaServiceWorkerVersionPlugin(): Plugin {
  let outDir = "dist";
  return {
    name: "viralflow-sw-version",
    apply: "build",
    configResolved(config) {
      outDir = path.resolve(config.root, config.build.outDir);
    },
    closeBundle() {
      const swPath = path.join(outDir, "sw.js");
      if (!fs.existsSync(swPath)) {
        return;
      }
      const assetsDir = path.join(outDir, "assets");
      const assetFiles = fs.existsSync(assetsDir) ? fs.readdirSync(assetsDir).sort() : [];
      const versionHash = createHash("sha256")
        .update(assetFiles.join("|"))
        .digest("hex")
        .slice(0, 12);
      const raw = fs.readFileSync(swPath, "utf8");
      fs.writeFileSync(swPath, raw.replace("__VF_SW_CACHE_VERSION__", `v-${versionHash}`), "utf8");
    },
  };
}

export default defineConfig({
  plugins: [react(), tailwindcss(), pwaServiceWorkerVersionPlugin()],
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  build: {
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            {
              name: "vendor-react",
              test: /node_modules[\\/](react|react-dom|react-router|@tanstack[\\/]react-query)[\\/]/,
            },
          ],
        },
      },
    },
  },
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": {
        target: BACKEND_DEV_ORIGIN,
        changeOrigin: false,
      },
      "/health": {
        target: BACKEND_DEV_ORIGIN,
        changeOrigin: false,
      },
      "/ready": {
        target: BACKEND_DEV_ORIGIN,
        changeOrigin: false,
      },
    },
  },
  preview: {
    host: "127.0.0.1",
    port: 4173,
    strictPort: true,
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/**/*.{test,spec}.{ts,tsx}"],
    css: false,
    testTimeout: 10_000,
  },
});
