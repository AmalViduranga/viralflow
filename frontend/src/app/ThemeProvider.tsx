import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";

import { ThemeContext, type ThemeContextValue } from "@/hooks/useTheme";
import { applyThemeToDocument, readStoredTheme, type Theme, writeStoredTheme } from "@/lib/theme";

export interface ThemeProviderProps {
  readonly children: ReactNode;
  readonly initialTheme?: Theme;
}

export function ThemeProvider({ children, initialTheme }: ThemeProviderProps) {
  const [theme, setThemeState] = useState<Theme>(() => initialTheme ?? readStoredTheme());
  const shouldPersistRef = useRef(false);

  useEffect(() => {
    applyThemeToDocument(theme);
    if (shouldPersistRef.current) {
      writeStoredTheme(theme);
    }
  }, [theme]);

  const setTheme = useCallback((nextTheme: Theme) => {
    shouldPersistRef.current = true;
    setThemeState(nextTheme);
  }, []);

  const toggleTheme = useCallback(() => {
    shouldPersistRef.current = true;
    setThemeState((current) => (current === "dark" ? "light" : "dark"));
  }, []);

  const value = useMemo<ThemeContextValue>(
    () => ({ theme, setTheme, toggleTheme }),
    [theme, setTheme, toggleTheme],
  );

  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>;
}
