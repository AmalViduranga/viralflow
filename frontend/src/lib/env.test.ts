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

  it("normalizes trailing slashes for valid relative and HTTPS API base URLs", () => {
    expect(resolveApiBaseUrl("/api/v1/")).toBe("/api/v1");
    expect(resolveApiBaseUrl("/")).toBe("/");
    expect(resolveApiBaseUrl("https://api.viralflow.example/api/v1///")).toBe(
      "https://api.viralflow.example/api/v1",
    );
    expect(resolveApiBaseUrl("https://api.viralflow.example/")).toBe(
      "https://api.viralflow.example",
    );

    const config = getFrontendConfig({
      VITE_API_BASE_URL: "https://api.viralflow.example/api/v1/",
    });
    expect(config).toEqual({
      apiBaseUrl: "https://api.viralflow.example/api/v1",
      isSameOriginApi: false,
    });
  });

  it("rejects protocol-relative URLs, backslashes, and cross-origin normalization", () => {
    expect(() => resolveApiBaseUrl("//evil.example/api")).toThrow(/protocol-relative/i);
    expect(() => resolveApiBaseUrl("/\\evil.example/api")).toThrow(/backslashes/i);
    expect(() => resolveApiBaseUrl("https://api.viralflow.example\\@evil.example")).toThrow(
      /backslashes/i,
    );
  });

  it("rejects embedded URL credentials", () => {
    expect(() => resolveApiBaseUrl("https://user:pass@api.viralflow.example/api/v1")).toThrow(
      /credentials/i,
    );
    expect(() => resolveApiBaseUrl("https://user@api.viralflow.example/api/v1")).toThrow(
      /credentials/i,
    );
    expect(() => resolveApiBaseUrl("https://@api.viralflow.example/api/v1")).toThrow(
      /credentials/i,
    );
  });

  it("rejects control characters, query strings, fragments, and unsafe schemes", () => {
    expect(() => resolveApiBaseUrl("/api/v1\r\nX-Injected: 1")).toThrow(/control characters/i);
    expect(() => resolveApiBaseUrl("/api/v1\t")).toThrow(/control characters/i);
    expect(() => resolveApiBaseUrl("/api/v1?debug=1")).toThrow(/query strings or URL fragments/i);
    expect(() => resolveApiBaseUrl("/api/v1#section")).toThrow(/query strings or URL fragments/i);
    expect(() => resolveApiBaseUrl("https://api.viralflow.example/api/v1?x=1")).toThrow(
      /query strings or URL fragments/i,
    );
    expect(() => resolveApiBaseUrl("https://api.viralflow.example/api/v1#top")).toThrow(
      /query strings or URL fragments/i,
    );
    expect(() => resolveApiBaseUrl("javascript:alert(1)")).toThrow(/http:\/\/ or https:\/\//i);
    expect(() => resolveApiBaseUrl("not a valid url")).toThrow(/relative path/i);
  });
});
