export const SIDEBAR_STORAGE_KEY = "viralflow-sidebar-collapsed";

export function readSidebarCollapsed(storage?: Pick<Storage, "getItem"> | null): boolean {
  try {
    const resolved =
      storage !== undefined ? storage : typeof window !== "undefined" ? window.localStorage : null;
    if (!resolved) {
      return false;
    }
    return resolved.getItem(SIDEBAR_STORAGE_KEY) === "true";
  } catch {
    return false;
  }
}

export function writeSidebarCollapsed(
  collapsed: boolean,
  storage?: Pick<Storage, "setItem"> | null,
): boolean {
  try {
    const resolved =
      storage !== undefined ? storage : typeof window !== "undefined" ? window.localStorage : null;
    if (!resolved) {
      return false;
    }
    resolved.setItem(SIDEBAR_STORAGE_KEY, collapsed ? "true" : "false");
    return true;
  } catch {
    return false;
  }
}
