import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, beforeAll, vi } from "vitest";

/**
 * Guard offline unit & integration tests against accidental real network requests
 * (for example, forgetting to inject a mocked API client into AppShell/OverviewPage).
 * Tests that explicitly mock `globalThis.fetch` via `vi.spyOn(globalThis, "fetch")`
 * or pass a custom `fetch` into `createApiClient` continue to work normally.
 */
beforeAll(() => {
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
    const url =
      typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    throw new TypeError(`Unmocked fetch blocked in offline test environment: ${url}`);
  }) as typeof fetch;
});

afterEach(() => {
  cleanup();
});
