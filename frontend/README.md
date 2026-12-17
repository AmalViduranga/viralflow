# Frontend

Admin web application for managing ViralFlow channels, editorial workflows, content approvals, publishing schedules, and analytics.

> **Status:** Directory scaffolded. Application initialization (React, TypeScript, Vite) is planned for a future task.

## Planned Stack

- React
- TypeScript
- Vite
- Tailwind CSS
- shadcn/ui

## Intended Responsibilities

- Provide an authenticated admin dashboard for managing channels (starting with **TwistLoop** and extensible to additional independent channels).
- Present discovered trends, generated scripts, rendered video previews, and job execution status for editorial review.
- Allow scheduling, approving, or cancelling publishing runs to YouTube Shorts and Facebook Reels.
- Display cross-platform analytics and channel performance summaries.

## Architectural Boundaries

- **API-Only Communication:** The frontend communicates exclusively with the FastAPI backend via versioned HTTP APIs. It never connects directly to PostgreSQL, the AI worker, or third-party AI/publishing services.
- **No Private Credentials:** The frontend never receives or stores private AI provider keys, database credentials, or YouTube/Facebook publishing tokens. Only non-sensitive public configuration (such as the backend API base URL) may be exposed to browser builds.
- **Logical Channel Isolation:** UI views and API requests are scoped by channel context so future channels remain cleanly separated.
- **No Build Artifacts in Git:** Dependencies (`node_modules/`), Vite caches, and production build outputs (`dist/`) are excluded from version control.
