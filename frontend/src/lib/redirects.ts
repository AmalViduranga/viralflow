import { ROUTES } from "@/app/routes";

const VALIDATION_BASE_ORIGIN = "https://viralflow.invalid";
// eslint-disable-next-line no-control-regex -- intentionally detects ASCII control characters
const CONTROL_CHAR_PATTERN = /[\u0000-\u001F\u007F]/;

/**
 * Validate and sanitize an internal post-authentication redirect path.
 * Rejects absolute URLs, protocol-relative URLs, backslashes, control characters,
 * and authentication routes to prevent open redirects and redirect loops.
 */
export function sanitizeRedirectPath(
  rawTarget: unknown,
  fallback: string = ROUTES.OVERVIEW,
): string {
  if (typeof rawTarget !== "string") {
    return fallback;
  }

  const trimmed = rawTarget.trim();
  if (
    trimmed === "" ||
    !trimmed.startsWith("/") ||
    trimmed.startsWith("//") ||
    trimmed.includes("\\") ||
    CONTROL_CHAR_PATTERN.test(trimmed)
  ) {
    return fallback;
  }

  let parsed: URL;
  try {
    parsed = new URL(trimmed, VALIDATION_BASE_ORIGIN);
  } catch {
    return fallback;
  }

  if (parsed.origin !== VALIDATION_BASE_ORIGIN) {
    return fallback;
  }

  if (parsed.username !== "" || parsed.password !== "") {
    return fallback;
  }

  const normalizedPathname = parsed.pathname.replace(/\/+$/, "") || "/";
  if (normalizedPathname === ROUTES.LOGIN || normalizedPathname.startsWith(`${ROUTES.LOGIN}/`)) {
    return fallback;
  }

  return `${parsed.pathname}${parsed.search}${parsed.hash}`;
}
