import { BrowserRouter } from "react-router";

import { AppRoutes } from "@/app/AppRouter";

export function App() {
  return (
    <BrowserRouter>
      <AppRoutes />
    </BrowserRouter>
  );
}

export default App;
