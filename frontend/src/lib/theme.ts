export type Theme = "dark" | "light";

export const DEFAULT_THEME: Theme = "dark";
export const THEME_STORAGE_KEY = "viralflow-theme";

export function parseStoredTheme(rawValue: string | null | undefined): Theme {
  return rawValue === "light" ? "light" : DEFAULT_THEME;
}

export function readStoredTheme(storage?: Pick<Storage, "getItem"> | null): Theme {
  try {
    const resolvedStorage =
      storage !== undefined ? storage : typeof window !== "undefined" ? window.localStorage : null;
    if (!resolvedStorage) {
      return DEFAULT_THEME;
    }
    return parseStoredTheme(resolvedStorage.getItem(THEME_STORAGE_KEY));
  } catch {
    return DEFAULT_THEME;
  }
}

export function writeStoredTheme(theme: Theme, storage?: Pick<Storage, "setItem"> | null): boolean {
  try {
    const resolvedStorage =
      storage !== undefined ? storage : typeof window !== "undefined" ? window.localStorage : null;
    if (!resolvedStorage) {
      return false;
    }
    resolvedStorage.setItem(THEME_STORAGE_KEY, theme);
    return true;
  } catch {
    return false;
  }
}

export function applyThemeToDocument(theme: Theme, doc: Document | undefined = document): void {
  if (!doc?.documentElement) {
    return;
  }
  const root = doc.documentElement;
  root.classList.remove("dark", "light");
  root.classList.add(theme);
  root.setAttribute("data-theme", theme);
  root.style.colorScheme = theme;

  const themeMeta = doc.querySelector('meta[name="theme-color"]');
  if (themeMeta) {
    themeMeta.setAttribute("content", theme === "light" ? "#F6F6FA" : "#0E0E13");
  }
}
