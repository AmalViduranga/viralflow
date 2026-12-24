import type { FrontendConfig } from "@/types/env";

export const DEFAULT_API_BASE_URL = "/api/v1";

const VALIDATION_BASE_ORIGIN = "https://viralflow.invalid";
// eslint-disable-next-line no-control-regex -- intentionally detects ASCII control characters
const CONTROL_CHAR_PATTERN = /[\u0000-\u001F\u007F]/;

/**
 * Normalize and validate the public API base URL configured via VITE_API_BASE_URL.
 * Defaults to same-origin `/api/v1` so cookie-based authentication and Vite's dev
 * proxy work without exposing secrets or weakening Origin protections.
 */
export function resolveApiBaseUrl(rawValue?: string): string {
  const raw = rawValue ?? "";
  if (CONTROL_CHAR_PATTERN.test(raw)) {
    throw new Error("VITE_API_BASE_URL must not contain control characters.");
  }

  const trimmed = raw.trim();
  if (trimmed === "") {
    return DEFAULT_API_BASE_URL;
  }

  if (trimmed.includes("\\")) {
    throw new Error("VITE_API_BASE_URL must not contain backslashes.");
  }

  if (trimmed.includes("?") || trimmed.includes("#")) {
    throw new Error("VITE_API_BASE_URL must not contain query strings or URL fragments.");
  }

  if (trimmed.startsWith("/")) {
    if (trimmed.startsWith("//")) {
      throw new Error("VITE_API_BASE_URL must not use a protocol-relative URL.");
    }

    let resolved: URL;
    try {
      resolved = new URL(trimmed, VALIDATION_BASE_ORIGIN);
    } catch {
      throw new Error("VITE_API_BASE_URL must be a valid relative path (e.g. /api/v1).");
    }

    if (resolved.origin !== VALIDATION_BASE_ORIGIN) {
      throw new Error("VITE_API_BASE_URL relative paths must not resolve to another origin.");
    }

    if (resolved.username !== "" || resolved.password !== "") {
      throw new Error("VITE_API_BASE_URL must not contain embedded credentials.");
    }

    if (resolved.search !== "" || resolved.hash !== "") {
      throw new Error("VITE_API_BASE_URL must not contain query strings or URL fragments.");
    }

    const normalizedPath = resolved.pathname.replace(/\/+$/, "");
    return normalizedPath === "" ? "/" : normalizedPath;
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

  const authority = trimmed.slice(parsed.protocol.length + 2).split("/")[0] ?? "";
  if (parsed.username !== "" || parsed.password !== "" || authority.includes("@")) {
    throw new Error("VITE_API_BASE_URL must not contain embedded URL credentials.");
  }

  if (parsed.search !== "" || parsed.hash !== "") {
    throw new Error("VITE_API_BASE_URL must not contain query strings or URL fragments.");
  }

  const normalizedPath = parsed.pathname.replace(/\/+$/, "");
  return normalizedPath === "" ? parsed.origin : `${parsed.origin}${normalizedPath}`;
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
