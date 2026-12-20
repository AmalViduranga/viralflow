import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  applyThemeToDocument,
  DEFAULT_THEME,
  parseStoredTheme,
  readStoredTheme,
  THEME_STORAGE_KEY,
  writeStoredTheme,
} from "@/lib/theme";

describe("theme persistence and document application", () => {
  beforeEach(() => {
    window.localStorage.clear();
    document.documentElement.className = "";
    document.documentElement.removeAttribute("data-theme");
    document.documentElement.style.colorScheme = "";
  });

  it("defaults to dark theme for missing or corrupted storage values", () => {
    expect(parseStoredTheme(null)).toBe(DEFAULT_THEME);
    expect(parseStoredTheme(undefined)).toBe("dark");
    expect(parseStoredTheme("")).toBe("dark");
    expect(parseStoredTheme("neon-purple")).toBe("dark");
    expect(parseStoredTheme("LIGHT")).toBe("dark");
    expect(parseStoredTheme("light")).toBe("light");
  });

  it("persists and reads theme preference safely in localStorage", () => {
    expect(readStoredTheme()).toBe("dark");
    expect(writeStoredTheme("light")).toBe(true);
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe("light");
    expect(readStoredTheme()).toBe("light");

    expect(writeStoredTheme("dark")).toBe(true);
    expect(readStoredTheme()).toBe("dark");
  });

  it("handles inaccessible or throwing storage gracefully without crashing", () => {
    const throwingStorage = {
      getItem: vi.fn(() => {
        throw new Error("SecurityError: storage denied");
      }),
      setItem: vi.fn(() => {
        throw new Error("QuotaExceededError");
      }),
    };

    expect(readStoredTheme(throwingStorage)).toBe("dark");
    expect(writeStoredTheme("light", throwingStorage)).toBe(false);
    expect(readStoredTheme(null)).toBe("dark");
    expect(writeStoredTheme("light", null)).toBe(false);
  });

  it("applies class, data-theme attribute, and color-scheme to documentElement", () => {
    applyThemeToDocument("light");
    expect(document.documentElement.classList.contains("light")).toBe(true);
    expect(document.documentElement.classList.contains("dark")).toBe(false);
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    expect(document.documentElement.style.colorScheme).toBe("light");

    applyThemeToDocument("dark");
    expect(document.documentElement.classList.contains("dark")).toBe(true);
    expect(document.documentElement.classList.contains("light")).toBe(false);
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
    expect(document.documentElement.style.colorScheme).toBe("dark");
  });
});
