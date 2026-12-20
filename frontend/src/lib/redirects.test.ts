import { describe, expect, it } from "vitest";

import { ROUTES } from "@/app/routes";
import { sanitizeRedirectPath } from "@/lib/redirects";

describe("sanitizeRedirectPath", () => {
  it("preserves safe internal application paths including query and hash", () => {
    expect(sanitizeRedirectPath("/channels")).toBe("/channels");
    expect(sanitizeRedirectPath("/sessions?device=mobile#active")).toBe(
      "/sessions?device=mobile#active",
    );
    expect(sanitizeRedirectPath("/settings")).toBe("/settings");
  });

  it("rejects external origins, protocol-relative paths, backslashes, and control characters", () => {
    expect(sanitizeRedirectPath("https://attacker.invalid/channels")).toBe(ROUTES.OVERVIEW);
    expect(sanitizeRedirectPath("http://attacker.invalid/overview")).toBe(ROUTES.OVERVIEW);
    expect(sanitizeRedirectPath("//attacker.invalid/overview")).toBe(ROUTES.OVERVIEW);
    expect(sanitizeRedirectPath("/\\attacker.invalid")).toBe(ROUTES.OVERVIEW);
    expect(sanitizeRedirectPath("javascript:alert(1)")).toBe(ROUTES.OVERVIEW);
    expect(sanitizeRedirectPath("/channels\r\nSet-Cookie: x=1")).toBe(ROUTES.OVERVIEW);
    expect(sanitizeRedirectPath("")).toBe(ROUTES.OVERVIEW);
    expect(sanitizeRedirectPath(null)).toBe(ROUTES.OVERVIEW);
  });

  it("prevents authentication redirect loops by rejecting /login destinations", () => {
    expect(sanitizeRedirectPath("/login")).toBe(ROUTES.OVERVIEW);
    expect(sanitizeRedirectPath("/login/")).toBe(ROUTES.OVERVIEW);
    expect(sanitizeRedirectPath("/login?next=/overview")).toBe(ROUTES.OVERVIEW);
    expect(sanitizeRedirectPath("/login/mfa")).toBe(ROUTES.OVERVIEW);
  });
});
