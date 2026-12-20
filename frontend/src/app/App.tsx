import { getFrontendConfig } from "@/lib/env";

export function App() {
  const { apiBaseUrl } = getFrontendConfig();

  return (
    <main className="flex min-h-screen flex-col items-center justify-center bg-[#0B0D12] px-6 py-12 text-[#F5F7FA]">
      <section
        aria-labelledby="viralflow-title"
        className="w-full max-w-lg rounded-2xl border border-white/10 bg-[#121620] p-8 shadow-2xl"
      >
        <div className="mb-6 flex items-center gap-3">
          <span
            aria-hidden="true"
            className="inline-flex h-9 w-9 items-center justify-center rounded-lg bg-[#7C5CFF]/15 ring-1 ring-[#7C5CFF]/40"
          >
            <svg width="20" height="20" viewBox="0 0 32 32" fill="none">
              <path
                d="M8.5 10.5L14.5 22.5L23.5 9.5"
                stroke="#7C5CFF"
                strokeWidth="3"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
              <circle cx="23.5" cy="9.5" r="2" fill="#A78BFA" />
            </svg>
          </span>
          <div>
            <h1 id="viralflow-title" className="text-xl font-semibold tracking-tight text-white">
              ViralFlow
            </h1>
            <p className="text-xs text-[#94A3B8]">Admin Frontend Foundation</p>
          </div>
        </div>

        <p className="text-sm leading-relaxed text-[#CBD5E1]">
          The React, TypeScript, Vite, and Tailwind CSS frontend foundation is initialized. Design
          system tokens, navigation, and backend authentication interfaces will be layered onto this
          shell in upcoming Milestone 03 tasks.
        </p>

        <dl className="mt-6 grid grid-cols-1 gap-3 rounded-xl border border-white/8 bg-[#0B0D12]/70 p-4 text-xs">
          <div className="flex items-center justify-between gap-4">
            <dt className="text-[#94A3B8]">API Base Path</dt>
            <dd className="font-mono text-[#E2E8F0]">{apiBaseUrl}</dd>
          </div>
          <div className="flex items-center justify-between gap-4">
            <dt className="text-[#94A3B8]">Auth Storage Policy</dt>
            <dd className="text-[#E2E8F0]">HttpOnly cookies (no localStorage)</dd>
          </div>
        </dl>
      </section>
    </main>
  );
}

export default App;
