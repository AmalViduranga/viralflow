import { createContext, useContext } from "react";

import type { Theme } from "@/lib/theme";

export interface ThemeContextValue {
  readonly theme: Theme;
  readonly setTheme: (nextTheme: Theme) => void;
  readonly toggleTheme: () => void;
}

export const ThemeContext = createContext<ThemeContextValue | null>(null);

export function useTheme(): ThemeContextValue {
  const context = useContext(ThemeContext);
  if (!context) {
    throw new Error("useTheme must be used within a ThemeProvider.");
  }
  return context;
}
