# AI Worker

Background processing service for AI content generation, voiceover synthesis, programmatic visuals, and short-form video rendering.

> **Status:** Directory scaffolded. Worker runtime, AI provider adapters, and FFmpeg rendering pipelines are planned for a future task.

## Planned Stack

- Python
- Gemini API and configurable AI provider adapters
- Text-to-speech (TTS) providers
- FFmpeg and FFprobe
- Python media processing libraries
- Licensed media provider integrations and original programmatic graphics/animations

## Intended Responsibilities

- Poll and claim asynchronous jobs from the PostgreSQL-backed job queue submitted by the backend.
- Execute trend enrichment, script generation, caption timing, and metadata drafting using configurable AI providers.
- Synthesize audio narration via configured TTS providers and fetch or generate original/licensed visual assets.
- Render vertical short-form videos compliant with YouTube Shorts and Facebook Reels specifications using FFmpeg/FFprobe and programmatic animation tooling.
- Persist job progress, structured outputs, and asset references back to PostgreSQL while enforcing bounded concurrency and temporary file cleanup for resource-constrained hosts.

## Architectural Boundaries

- **Asynchronous Execution Only:** The AI worker does not serve public HTTP traffic or interact directly with the frontend.
- **Database-Backed Coordination:** Job intake, status transitions, retries, and failure reporting are coordinated through PostgreSQL alongside the backend.
- **Strict Channel Scoping:** Every job executes within a single channel's context, branding assets, and editorial configuration so channel data stays isolated.
- **No Generated Media in Git:** Generated videos, temporary audio clips, rendered frames, downloaded stock media, model weights, and scratch caches must always reside in ignored runtime/storage directories and never enter version control.
- **Server-Only Secrets:** External AI, TTS, and licensed media provider API keys are injected at runtime on the server and are never committed to the repository or exposed to clients.
