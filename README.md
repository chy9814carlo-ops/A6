# A6 — Document Review Portal (Production)

FastAPI portal for submitting `.docx` operational report packages to the local
**A6 (`A6v0.2.0` / `A6(ollama)`)** Dify workflow, polling execution progress,
and reviewing rule-grouped findings page by page with sentence-level and
per-evidence PDF highlighting.

## Features

- **Document intake**: Upload slots for Current Report (`report_document`,
  required in UI), Proposal (`report_proposal`), Supporting Document
  (`supporting_doc`), and Previous Reports (`report_history`, multiple allowed),
  with selectable workflow `output_mode` (`json` or `human`).
- **Debug import mode**: Upload a saved `final.json` or full Dify
  `response.json` (up to 5 MB) with optional `.docx` files via
  `POST /api/runs/import` to inspect rendering and page highlighting offline
  without calling Dify.
- **Request tracking & requeue**: Each submission receives a stable
  `request_uuid` and `attempt` counter. Requeue creates a new attempt from the
  stored `.docx` originals without overwriting previous attempts.
- **Dedicated failure screen**: Failed or cancelled runs without a usable
  `final.json` open a failure screen showing the summarized error, expandable
  technical details (`workflow_error` / `parse_error`), run metadata, original
  `.docx` downloads, raw `response.json` download, and a requeue action.
- **DOCX → PDF conversion & PDF.js viewer**: LibreOffice converts uploaded
  `.docx` files to fixed-page PDFs cached on disk. The vendored PDF.js viewer
  provides page navigation, fit-width/zoom controls, pre-generated page
  thumbnails, and independent scrolling inside a fixed-height pane.
- **Rule-grouped findings & per-evidence highlighting**:
  - Findings in the middle pane are grouped by `(document_role, check)` with
    section counts (`N sections`) and section previews when a rule triggers in
    multiple places.
  - The detail pane lists clickable `Affected sections (N)` entries and
    per-evidence links (`evidence_locations[]`), jumping directly to each
    evidence item's page and highlight.
  - PyMuPDF (`PREP_VERSION = 14`) locates wrapped multi-line sentences, table
    rows/cells, cross-page quotes (filtering running page numbers and boilerplate
    footers via optional `template_profile.json` patterns), and exact-value inner
    boxes, with automatic scroll-to-highlight.
- **Image evidence tab**: Extracts images from source `.docx` files in document
  order with KPI/milestone mapping, descriptions, validity notes, and an
  explicit `Unrelated image` state when neither KPI nor milestone maps.
- **Proposal handling**: Proposal `.docx` files are stored for provenance and
  submitted to Dify, while their result-page document tab stays hidden.
- **ISO 24495 summary band**: Plain-language assessment summary with KPI,
  milestone, and not-verified snapshots.
- **Graceful fallbacks**: Unlocated findings remain visible and display
  `Page not located` rather than being dropped; older runs without stored
  originals still render their JSON/text output.
- **Report export**: Download a standalone offline HTML report or a vector
  annotated PDF audit report (including Assessment Summary, Current Report,
  and appended Supporting Document pages when present) for any completed run
  via `GET /api/runs/{run_id}/export`.
- **OpenAPI 3.1 documentation**: Interactive Swagger UI at `/docs`, ReDoc at
  `/redoc`, live schema at `/openapi.json`, and a checked-in snapshot at
  `openapi.json`.

## Requirements

- Python 3.15+ (see `.python-version`; `.venv` created via `uv` or `venv`)
- A running Dify instance (default `http://localhost/v1`) hosting the A6
  workflow (`A6v0.2.0` / `A6(ollama)`)
- LibreOffice installed with the console binary `soffice.com` (default:
  `C:\Program Files\LibreOffice\program\soffice.com`)

## Install

From this project directory (`A6-UI-production\A6`):

```powershell
.\.venv\Scripts\python.exe -m ensurepip --upgrade
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Or install in editable mode from `pyproject.toml`:

```powershell
.\.venv\Scripts\python.exe -m pip install -e .
```

## Configuration (`.env`)

Copy `.env.example` to `.env` in the project root (`.env` is gitignored;
`DIFY_API_KEY` is required at startup and must never be committed):

```env
DIFY_BASE_URL=http://localhost/v1
DIFY_API_KEY=app-your-key-here
DIFY_USER=a6-portal
DIFY_TIMEOUT=3600
UI_HOST=0.0.0.0
UI_PORT=8000
MAX_FILE_SIZE_MB=15
SOFFICE_PATH=C:\Program Files\LibreOffice\program\soffice.com
```

| Variable | Default | Purpose |
|---|---|---|
| `DIFY_BASE_URL` | `http://localhost/v1` | Dify API base URL (`/v1` appended if omitted) |
| `DIFY_API_KEY` | *(required)* | Bearer API key for the A6 Dify workflow app |
| `DIFY_USER` | `a6-portal` | User label sent with Dify upload and workflow requests |
| `DIFY_TIMEOUT` | `3600` | HTTP read timeout (seconds) for blocking workflow calls |
| `UI_HOST` | `127.0.0.1` | Bind host when running `ui.startup` / `python -m ui.app` |
| `UI_PORT` | `8000` | Bind port when running `ui.startup` / `python -m ui.app` |
| `MAX_FILE_SIZE_MB` | `15` | Per-file upload limit in MB (must be `<=` Dify limit) |
| `SOFFICE_PATH` | `C:\Program Files\LibreOffice\program\soffice.com` | LibreOffice console binary for headless DOCX → PDF conversion |

## Run

Using the helper script (defaults to `0.0.0.0:7999`):

```powershell
.\run.ps1
# Or customize bind host/port:
.\run.ps1 -BindHost 127.0.0.1 -Port 8000
```

Or run Uvicorn directly (uses your chosen host/port):

```powershell
.\.venv\Scripts\python.exe -m uvicorn ui.app:app --app-dir src --host 0.0.0.0 --port 7999
```

Or run the package entry point (uses `UI_HOST` / `UI_PORT` from `.env`):

```powershell
.\.venv\Scripts\python.exe -m ui.startup
```

Open <http://127.0.0.1:7999> (when started via `.\run.ps1`) or
<http://127.0.0.1:8000> (when started via `UI_PORT=8000`). Do **not** open
`src/ui/templates/index.html` directly from disk — static assets only resolve
when served by Uvicorn.

Interactive API docs:

- Swagger UI: `/docs`
- ReDoc: `/redoc`
- Live OpenAPI 3.1 JSON: `/openapi.json` (exported snapshot in `openapi.json`)

Deep links:

```text
http://127.0.0.1:7999/?run=<run_id>
http://127.0.0.1:7999/?run=<run_id>&finding=2
```

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Note: synthetic locator and multi-evidence tests run standalone; real-run
regression tests automatically skip if their local sample run directories are
not present.

## How It Works

1. Uploaded `.docx` files are saved under `runs/<run_id>/documents/` before
   Dify is called.
2. A background worker uploads each file to `POST {DIFY_BASE_URL}/files/upload`
   and invokes `POST {DIFY_BASE_URL}/workflows/run` in `blocking` mode; the
   browser polls `GET /api/runs/{run_id}`.
3. On completion, `parsing.extract_output()` parses `data.outputs.text` (or
   `final_json`) via direct JSON → fenced code block → `{...}` substring
   fallback and writes `final.json`, `response.json`, `output.txt`,
   `output_meta.json`, and `result.json`.
4. If the workflow returns an error or unparseable output, the run is marked
   `failed` with `workflow_status`, `workflow_error`, and `response.json`
   preserved so the failure screen can display details and requeue.
5. Background warm-up (`documents.warm_run`) converts non-proposal `.docx` files
   to PDF via LibreOffice (`--headless --convert-to pdf`), computes
   `prep.json` (`PREP_VERSION = 14`) with sentence/cell/cross-page/per-evidence
   highlights, extracts DOCX images in document order, renders JPEG page
   thumbnails, and writes `record.json` with SHA-256 hashes. If warm-up is still
   running, the first view falls back to lazy preparation.
6. Template profile support: `documents.py` optionally loads
   `running_chrome_patterns` from `../../nodes/template_profile.json` (falling
   back to built-in page-number and boilerplate-footer regexes) so cross-page
   quotes match cleanly across headers/footers.

Import mode (`POST /api/runs/import`) skips steps 2–3, saves the original upload
as `source_result.json`, writes `final.json`/`result.json`, marks
`source: "import"`, and launches the same warm-up pipeline.

## API Reference

Full OpenAPI 3.1.0 schema is exported in [`openapi.json`](openapi.json) and
served live at `GET /openapi.json`. A dummy submit request reference (covering
`POST /api/runs`, the downstream Dify `/v1/workflows/run` JSON payload, and
`POST /api/runs/import`) is provided in `../dummy_submit_request.json`.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | Portal HTML with cache-busted CSS/JS |
| `POST` | `/api/runs` | Upload `.docx` files (`multipart/form-data`) + `output_mode` (`json` \| `human`) and start a workflow run |
| `POST` | `/api/runs/import` | Debug import of `final.json` or Dify `response.json` (`<= 5 MB`) with optional `.docx` files |
| `GET` | `/api/runs/{run_id}` | Run status, elapsed time, parsed `final`/`result`/`meta`, `_workflow` error summary, and document list |
| `DELETE` | `/api/runs/{run_id}` | Delete a non-active run and its stored files |
| `POST` | `/api/runs/{run_id}/cancel` | Mark an active run (`pending`/`uploading`/`running`/`parsing`) as cancelled |
| `POST` | `/api/runs/{run_id}/requeue` | Start a new attempt (`attempt + 1`) from stored `.docx` files with the same `request_uuid` |
| `GET` | `/api/runs/{run_id}/documents` | List stored documents for a run |
| `GET` | `/api/runs/{run_id}/documents/{role}/original` | Download original `.docx` (`?index=1`) |
| `GET` | `/api/runs/{run_id}/documents/{role}/pdf` | Download/view cached PDF (`?index=1`, converts on demand) |
| `GET` | `/api/runs/{run_id}/documents/{role}/prep` | Finding locations (`evidence_locations[]`), highlight rects, headings (`?index=1`) |
| `GET` | `/api/runs/{run_id}/documents/{role}/thumbnails/{page}` | Pre-generated JPEG page thumbnail (`?index=1`) |
| `GET` | `/api/runs/{run_id}/images` | Extracted image evidence manifest with local image URLs |
| `GET` | `/api/runs/{run_id}/images/{source}/{image_index}` | Serve an extracted evidence image |
| `GET` | `/api/runs/{run_id}/record` | Provenance record (`record.json`) with original file sizes and SHA-256 hashes |
| `GET` | `/api/runs/{run_id}/download` | Download a run artifact (`?artifact=output.txt`, `response.json`, `final.json`, `result.json`, etc.) |
| `GET` | `/api/runs/{run_id}/export` | Export standalone offline HTML or vector annotated PDF audit report with appended supporting doc when present (`?format=html\|pdf`) |
| `GET` | `/api/history` | List recent runs (`?limit=50`) |
| `DELETE` | `/api/history` | Delete all stored runs (rejected with `409` if any run is active) |
| `GET` | `/api/health` | Dify `/v1/info` connectivity, static assets, runs dir, and LibreOffice status |

### Field & Role Mapping

| Portal form field (`POST /api/runs`) | Stored role (`documents.json`) | Dify input variable |
|---|---|---|
| `report_document` | `report_final` | `report_document` |
| `report_proposal` | `proposal` | `report_proposal` |
| `supporting_doc` | `supporting_doc` | `supporting_doc` |
| `report_history` (multiple) | `history` (`index=1, 2, ...`) | `report_history` (array) |
| `output_mode` (`json` \| `human`) | *(index metadata)* | `output_mode` |

## Storage Layout

```text
runs/
  _runs.json
  <run_id>/
    final.json
    response.json
    output.txt
    output_meta.json
    result.json
    documents.json
    images.json
    record.json
    source_result.json     # imported runs only
    images/
      support/
        001.png
    thumbnails/
      report_final_001/
        001.jpg
    documents/
      report_final/
        original.docx
        document.pdf
        prep.json
      supporting_doc/
        ...
      proposal/
        ...
      history/
        001.docx
        001.pdf
        001.prep.json
```

## Notes and Limits

- The A6 workflow returns `page: null` with `page_status: "unavailable_plugin_only"`.
  Page numbers are therefore **inferred** from the LibreOffice PDF text and
  labelled as inferred in the UI.
- LibreOffice pagination may differ slightly from Microsoft Word due to font
  substitution; the converted PDF is the source of truth for highlights.
- Scanned or image-only supporting documents contain little selectable text;
  those findings may show `Page not located` instead of an exact box.
- PDF.js is vendored under `src/ui/static/vendor/pdfjs/`; no external CDN is
  used.
- After modifying locator logic in `src/ui/documents.py`, bump `PREP_VERSION`
  (currently `14`) and restart the server so cached `prep.json` files
  regenerate.
