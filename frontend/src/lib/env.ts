import type { FrontendConfig } from "@/types/env";

export const DEFAULT_API_BASE_URL = "/api/v1";

/**
 * Normalize and validate the public API base URL configured via VITE_API_BASE_URL.
 * Defaults to same-origin `/api/v1` so cookie-based authentication and Vite's dev
 * proxy work without exposing secrets or weakening Origin protections.
 */
export function resolveApiBaseUrl(rawValue?: string): string {
  const trimmed = rawValue?.trim() ?? "";
  if (trimmed === "") {
    return DEFAULT_API_BASE_URL;
  }

  if (trimmed.startsWith("/")) {
    if (trimmed.startsWith("//")) {
      throw new Error("VITE_API_BASE_URL must not use a protocol-relative URL.");
    }
    const normalized = trimmed.replace(/\/+$/, "");
    return normalized === "" ? "/" : normalized;
  }

  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error(
      "VITE_API_BASE_URL must be a relative path (e.g. /api/v1) or valid HTTP(S) URL.",
    );
  }

  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
    throw new Error("VITE_API_BASE_URL must use http:// or https:// when specifying an origin.");
  }

  return trimmed.replace(/\/+$/, "");
}

export function getFrontendConfig(
  env: Pick<ImportMetaEnv, "VITE_API_BASE_URL"> = import.meta.env,
): FrontendConfig {
  const apiBaseUrl = resolveApiBaseUrl(env.VITE_API_BASE_URL);
  return {
    apiBaseUrl,
    isSameOriginApi: apiBaseUrl.startsWith("/"),
  };
}
