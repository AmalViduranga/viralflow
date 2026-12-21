# How to Run ViralFlow Locally

Open **two** PowerShell terminals in the repository root (`e:\UOM\ViralFlow\viralflow`).

---

## 1. Run the Backend (FastAPI)

In **Terminal 1**:

```powershell
cd backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

- Backend API: `http://127.0.0.1:8000`
- Health check: `http://127.0.0.1:8000/health`
- Readiness check: `http://127.0.0.1:8000/ready`
- Swagger UI (development only): `http://127.0.0.1:8000/docs`

---

## 2. Run the Frontend (React + Vite)

In **Terminal 2**:

```powershell
$env:PATH = "$PWD\frontend\.tools\node;$env:PATH"
cd frontend
npm run dev -- --host 127.0.0.1 --port 5173
```

- Admin Dashboard: `http://127.0.0.1:5173`

> Always open the app via `http://127.0.0.1:5173` (not `localhost`) so Vite proxies `/api/v1/*`, `/health`, and `/ready` to `http://127.0.0.1:8000` with matching origin and secure cookie handling.

---

## 3. Run Frontend Production Preview (Optional)

In **Terminal 2** (with the backend still running in Terminal 1):

```powershell
$env:PATH = "$PWD\frontend\.tools\node;$env:PATH"
cd frontend
npm run build
npm run preview
```

- Production preview: `http://127.0.0.1:4173`

---

## 4. Stop the Servers

Press `Ctrl + C` in each terminal.
