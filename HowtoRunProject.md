# How to Run ViralFlow Locally

Step-by-step instructions to set up, run, and verify ViralFlow locally on **Windows PowerShell** and **Linux**.

> **Offline vs. Database-Required Commands:**
> - **100% Offline (no PostgreSQL or `.env` needed):** Backend `pytest`, AI Worker `pytest`, `python -m worker --help` / `--version` / `--check-config`, Alembic `--sql` generation, Pyrefly static analysis, and all Frontend lint/typecheck/Vitest/build/PWA checks.
> - **Requires PostgreSQL (`DATABASE_URL` configured in `.env`):** Running FastAPI (`/ready`, `/api/v1/*`), Alembic online migrations, CLI admin commands (`bootstrap-admin`), and running the AI Worker execution loop (`--once`, `--idle-exit-seconds`, `--daemon`).
> - **Never commit real `.env` files, database URLs, passwords, or encryption keys.**

---

## 1. Initial One-Time Environment Setup

### 1A. Backend (`backend/`)

**Windows PowerShell:**
```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-cache-dir -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pip check
Copy-Item .env.example .env  # Edit backend/.env locally with your dev DATABASE_URL and generated secrets
```

**Linux (Ubuntu 24.04 AMD64 / ARM64):**
```bash
cd backend
python3.13 -m venv .venv
./.venv/bin/python -m pip install --no-cache-dir -r requirements-dev.txt
./.venv/bin/python -m pip check
cp .env.example .env  # Edit backend/.env locally with your dev DATABASE_URL and generated secrets
```

### 1B. AI Worker (`ai-worker/`) — Dedicated Venv + Shared Editable Backend Package

`ai-worker/requirements.txt` installs `../backend` in editable mode (`-e ../backend` via `backend/pyproject.toml`) without pulling FastAPI, Uvicorn, Argon2, or Cryptography into the worker environment.

**Windows PowerShell:**
```powershell
cd ai-worker
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-cache-dir -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pip check
Copy-Item .env.example .env  # Edit ai-worker/.env locally with your dev DATABASE_URL (no auth/MFA secrets needed)
```

**Linux:**
```bash
cd ai-worker
python3.13 -m venv .venv
./.venv/bin/python -m pip install --no-cache-dir -r requirements-dev.txt
./.venv/bin/python -m pip check
cp .env.example .env  # Edit ai-worker/.env locally with your dev DATABASE_URL
```

### 1C. Frontend (`frontend/`)

Requires **Node.js `^22.22.2 || ^24.15.0 || >=26.0.0`** (see `frontend/.nvmrc`: `22.24.0`).

**Windows PowerShell** (using project-local Node if system Node is older):
```powershell
$env:PATH = "$PWD\frontend\.tools\node;$env:PATH"
cd frontend
npm ci
```

**Linux:**
```bash
cd frontend
nvm use  # or ensure Node 22.24.0+ is on PATH
npm ci
```

---

## 2. Start Services Locally

Open separate terminals from the repository root.

### Terminal 1 — FastAPI Backend (requires `backend/.env` with `DATABASE_URL`)

**Windows PowerShell:**
```powershell
cd backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

**Linux:**
```bash
cd backend
./.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

- API base: `http://127.0.0.1:8000`
- Health / Readiness: `http://127.0.0.1:8000/health` and `http://127.0.0.1:8000/ready`
- Swagger UI (development only): `http://127.0.0.1:8000/docs`

### Terminal 2 — Frontend Admin Dashboard (React + Vite)

**Windows PowerShell:**
```powershell
$env:PATH = "$PWD\frontend\.tools\node;$env:PATH"
cd frontend
npm run dev -- --host 127.0.0.1 --port 5173
```

**Linux:**
```bash
cd frontend
npm run dev -- --host 127.0.0.1 --port 5173
```

- Dashboard URL: `http://127.0.0.1:5173`
- Always open via `http://127.0.0.1:5173` (not `localhost`) so Vite's same-origin proxy to `127.0.0.1:8000` matches `TRUSTED_ORIGINS` and `__Host-` cookie rules cleanly.

Optional production preview (`http://127.0.0.1:4173`):
```powershell
npm run build
npm run preview -- --host 127.0.0.1 --port 4173
```

### Terminal 3 — AI Worker (`ai-worker/`)

#### A. Validate Configuration Offline (zero DB connection, safe for Neon Free Tier)

**Windows PowerShell:**
```powershell
cd ai-worker
.\.venv\Scripts\python.exe -m worker --check-config
```

**Linux:**
```bash
cd ai-worker
./.venv/bin/python -m worker --check-config
```

#### B. Run One Eligible Job and Exit (`--once` — Neon-safe)
```powershell
.\.venv\Scripts\python.exe -m worker --once
```

#### C. Development Auto-Idle-Exit Mode (`--idle-exit-seconds` — default Neon-safe dev mode)
Exits cleanly, marks the worker `offline`, and disposes its DB pool after 120 seconds with an empty queue so Neon Free compute can auto-suspend after 5 minutes:
```powershell
.\.venv\Scripts\python.exe -m worker --idle-exit-seconds 120
```

#### D. Continuous Daemon Mode (`--daemon` — production / local Docker PG only)
> Avoid leaving `--daemon` running indefinitely against Neon Free Tier, as periodic heartbeats prevent 5-minute compute auto-suspend.
```powershell
.\.venv\Scripts\python.exe -m worker --daemon
```

---

## 3. Safe Local Mock Job Verification (Non-Production Only)

Mock jobs (`mock_noop`, `mock_pipeline_simulation`) exercise the real PostgreSQL queue, subprocess isolation, heartbeats, cancellation, and UI **with zero AI/TTS/FFmpeg calls and zero publishing**. They are **hard-blocked** whenever `APP_ENV=production`.

1. In `backend/.env` (development only), set:
   ```text
   APP_ENV=development
   ENABLE_MOCK_JOBS=true
   ```
2. In `ai-worker/.env` (development only), set:
   ```text
   APP_ENV=development
   ENABLE_MOCK_HANDLERS=true
   ```
3. Start FastAPI (Terminal 1), Vite (Terminal 2), and AI Worker (Terminal 3 using `--idle-exit-seconds 120` or `--once`).
4. Sign in at `http://127.0.0.1:5173`, open **Jobs**, click **Run Mock Job (`DEV ONLY`)**, pick an **active** channel, select a scenario (`succeed`, `transient_fail_then_succeed`, `permanent_fail`, `timeout`, `slow_cancellable`, or `temp_file_check`), and observe live progress and attempt history.

---

## 4. Stopping Services

- Press `Ctrl + C` in each terminal.
- The AI worker intercepts `SIGINT` (and `SIGTERM` on Linux), enters `draining`, finishes or safely interrupts active work within `WORKER_SHUTDOWN_GRACE_SECONDS`, writes a final `offline` heartbeat, and disposes its SQLAlchemy engine cleanly.

---

## 5. Running Tests & Verification (100% Offline)

**Backend:**
```powershell
cd backend
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m alembic heads
.\.venv\Scripts\python.exe -W error -m pytest -q
```

**AI Worker:**
```powershell
cd ai-worker
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -W error -m pytest -q
```

**Frontend:**
```powershell
$env:PATH = "$PWD\frontend\.tools\node;$env:PATH"
cd frontend
npm run format:check
npm run lint
npm run typecheck
npm run test:run
npm run build
node scripts/verify-pwa-build.mjs
npm audit --audit-level=high
```

---

## 6. Troubleshooting Common Issues

- **`403 origin_not_allowed` or cookie login fails:** Ensure you open `http://127.0.0.1:5173` (matching `TRUSTED_ORIGINS=http://127.0.0.1:5173` in `backend/.env`), not `http://localhost:5173`.
- **Mock button hidden in `/jobs`:** Verify `APP_ENV=development` and `ENABLE_MOCK_JOBS=true` in `backend/.env`, restart FastAPI, and click **Refresh** in `/jobs`.
- **Queued mock job never starts:** Ensure the target channel status is `active` (workers never claim jobs for `draft`, `paused`, or `archived` channels) and the worker is running with `ENABLE_MOCK_HANDLERS=true`.
- **`WORKER_MIN_FREE_DISK_MIB` or TLS validation error on `--check-config`:** `WORKER_MIN_FREE_DISK_MIB` must be `>= 64`, and remote PostgreSQL URLs must include `sslmode=require`, `verify-ca`, or `verify-full` (loopback `127.0.0.1` allows local testing without remote TLS).
- **IDE shows stale Pyrefly errors across `ai-worker/` and `backend/`:** Ensure both `backend/.venv` and `ai-worker/.venv` are installed from their pinned `requirements-dev.txt` files and run **Developer: Reload Window** in your IDE so `ai-worker/pyrefly.toml` is reloaded.
