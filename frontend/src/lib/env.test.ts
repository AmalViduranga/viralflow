import { describe, expect, it } from "vitest";

import { DEFAULT_API_BASE_URL, getFrontendConfig, resolveApiBaseUrl } from "@/lib/env";

describe("frontend environment configuration", () => {
  it("defaults to same-origin /api/v1 when VITE_API_BASE_URL is unset or blank", () => {
    expect(resolveApiBaseUrl(undefined)).toBe(DEFAULT_API_BASE_URL);
    expect(resolveApiBaseUrl("   ")).toBe(DEFAULT_API_BASE_URL);

    const config = getFrontendConfig({ VITE_API_BASE_URL: "" });
    expect(config).toEqual({
      apiBaseUrl: "/api/v1",
      isSameOriginApi: true,
    });
  });

  it("normalizes trailing slashes for relative and HTTPS API base URLs", () => {
    expect(resolveApiBaseUrl("/api/v1/")).toBe("/api/v1");
    expect(resolveApiBaseUrl("https://api.viralflow.example/api/v1///")).toBe(
      "https://api.viralflow.example/api/v1",
    );

    const config = getFrontendConfig({
      VITE_API_BASE_URL: "https://api.viralflow.example/api/v1/",
    });
    expect(config).toEqual({
      apiBaseUrl: "https://api.viralflow.example/api/v1",
      isSameOriginApi: false,
    });
  });

  it("rejects protocol-relative and unsafe URL schemes", () => {
    expect(() => resolveApiBaseUrl("//evil.example/api")).toThrow(/protocol-relative/i);
    expect(() => resolveApiBaseUrl("javascript:alert(1)")).toThrow(/http:\/\/ or https:\/\//i);
    expect(() => resolveApiBaseUrl("not a valid url")).toThrow(/relative path/i);
  });
});
