# A6(ollama) — Document Upload Portal

A small FastAPI web portal for submitting `.docx` documents to the local Dify
workflow **A6(ollama)**, watching the run live, and viewing results.

## Prerequisites

- Python 3.15+ (the project's `.venv` was created by `uv`)
- A running Dify instance at `http://localhost/v1`

## Install

```powershell
cd A6\UI
.\.venv\Scripts\python.exe -m pip install -e .
```

## Run

```powershell
# Option 1 — via installed entry-point
.\.venv\Scripts\ui

# Option 2 — directly with uvicorn
cd C:\Users\User1\Desktop\project\A6\UI
.\.venv\Scripts\python.exe -m uvicorn ui.app:app --app-dir src --host 127.0.0.1 --port 8000

```

Open <http://127.0.0.1:8000> in your browser.

## Files

| File | Purpose |
|---|---|
| `src/ui/app.py` | FastAPI application & routes |
| `src/ui/dify.py` | Dify HTTP client (upload + workflow) |
| `src/ui/jobs.py` | Background worker thread manager |
| `src/ui/parsing.py` | Output parser (ported from `run_eval_cases.py`) |
| `src/ui/storage.py` | JSON-based run storage on disk |
| `templates/index.html` | Main page template |
| `static/app.js` | Client-side logic (submit → poll → display) |
| `static/style.css` | Minimal styling, no external deps |

## .env Variables

```env
DIFY_BASE_URL=http://localhost/v1    # Dify base URL
DIFY_API_KEY=app-xxx                # API key for the A6 workflow
DIFY_USER=a6-portal                # User label sent with every call
UI_HOST=127.0.0.1                   # Bind address (localhost only)
UI_PORT=8000                        # Port number
MAX_FILE_SIZE_MB=15                 # Per-file limit (must be ≤ Dify server limit)
```

## How It Works

1. **Upload** — Pick `.docx` files for the report, proposal, supporting doc, and optional history reports. Choose JSON or Human-readable output.
2. **Submit** — The portal uploads each file to Dify `/files/upload`, then runs the workflow in blocking mode. You get back a `run_id` immediately.
3. **Monitor** — The page polls `/api/runs/{run_id}` every 2 seconds, showing status badges and elapsed time as the run progresses.
4. **Result** — When Dify finishes, the portal parses the output using the same fallback chain from `run_eval_cases.py` (JSON → fenced code block → substring), displays findings, and saves all artifacts to disk under `runs/<run_id>/`.

## Run Storage

After each submission, artifacts are saved in `runs/<run_id>/`:

| Artifact | Content |
|---|---|
| `response.json` | Full Dify response body |
| `output.txt` | Raw text output (if any) |
| `output_meta.json` | How parsing was attempted |
| `result.json` | Compact result summary |
| `status.json` | Run metadata (status, files, timestamps) |

