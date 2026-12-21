import { QueryClientProvider } from "@tanstack/react-query";
import { useState } from "react";
import { BrowserRouter } from "react-router";

import { AppRoutes } from "@/app/AppRouter";
import { createAppQueryClient } from "@/app/queryClient";
import { AuthProvider } from "@/features/auth/AuthProvider";
import { PwaProvider } from "@/features/pwa/PwaProvider";

export function App() {
  const [queryClient] = useState(() => createAppQueryClient());

  return (
    <QueryClientProvider client={queryClient}>
      <PwaProvider>
        <AuthProvider>
          <BrowserRouter>
            <AppRoutes />
          </BrowserRouter>
        </AuthProvider>
      </PwaProvider>
    </QueryClientProvider>
  );
}

export default App;
