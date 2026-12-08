# A6(ollama) — Document Review Portal

FastAPI portal for submitting `.docx` documents to the local **A6(ollama)** Dify
workflow, then reviewing findings page by page with section highlighting.

## Features

- Intake rows for Current Report (required), Proposal, Supporting Document and
  Previous Reports (multiple).
- Live progress while Dify runs, plus Recent Runs with delete / clear.
- Each request gets a stable UUID. Requeue starts a new attempt from the stored
  DOCX files without overwriting the previous result.
- Failed workflows show a dedicated failure screen with the workflow error,
  original-document downloads, response download, and requeue action.
- DOCX → PDF conversion with LibreOffice, so pages are real, fixed pages.
- PDF.js viewer: page navigation, fit-width/zoom, pre-generated page
  thumbnails and independent scrolling inside a fixed-height document pane.
- Result layout: document viewer on the left, Findings in the middle, finding
  detail on the right. Clicking a finding switches to the evidence document,
  jumps to the page and highlights the matched sentence. Wrapped/multi-line
  sentences are highlighted line by line; the exact value gets a smaller inner
  box. Approximate/section-only matches are labelled in the finding list.
- Image evidence tab: images extracted from the source DOCX in document order,
  with KPI/milestone mapping, description on the right, and an explicit
  `Unrelated image` state when neither KPI nor milestone maps.
- Proposal is stored for the record but its result-page tab is hidden.
- Case-file visual language: 16px base type, paper, ink, one signal red for
  findings and the examiner stamp; Bahnschrift for the docket, Sitka Text for
  reading, Consolas for page references.
- ISO 24495 plain-language output in the Summary band, with KPI, milestone and
  not-verified snapshots.
- Fallbacks: findings are always shown; if a section cannot be located, the UI
  displays `Page not located` instead of hiding the finding.
- Debug import mode: upload a saved `final.json` or full Dify `response.json`
  with the source documents; the portal creates a completed run without calling
  Dify, so result rendering and page location can be tested offline.
- Old runs without stored originals still show their result JSON/output.

## Requirements

- Python 3.15+ (the project `.venv` was created by `uv`)
- A running Dify instance (`http://localhost/v1`) with the A6(ollama) workflow
- LibreOffice installed, including the console binary
  (`soffice.com`). Default path:
  `C:\Program Files\LibreOffice\program\soffice.com`

## Install

```powershell
cd A6\UI
.\.venv\Scripts\python.exe -m ensurepip --upgrade
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Or, if you prefer the project metadata:

```powershell
.\.venv\Scripts\python.exe -m pip install -e .
```

## Run

From `C:\Users\User1\Desktop\project\A6\UI`, the simplest option is:

```powershell
.\run.ps1
```

Or run uvicorn directly:

```powershell
.\.venv\Scripts\python.exe -m uvicorn ui.app:app --app-dir src --host 0.0.0.0 --port 8000
```

Open <http://127.0.0.1:8000>. Do **not** open
`src/ui/templates/index.html` as a file — `/static/style.css` only resolves
when the page is served by uvicorn.

`GET /api/health` reports the static directory, whether `style.css` and `app.js`
exist, the asset version, the runs directory, and the LibreOffice path. The
page also uses an mtime cache-buster on `style.css` / `app.js`.

Deep links:

```text
http://127.0.0.1:8000/?run=<run_id>
http://127.0.0.1:8000/?run=<run_id>&finding=2
```

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Configuration (`A6/UI/.env`)

```env
DIFY_BASE_URL=http://localhost/v1
DIFY_API_KEY=app-xxx
DIFY_USER=a6-portal
UI_HOST=127.0.0.1
UI_PORT=8000
MAX_FILE_SIZE_MB=15
SOFFICE_PATH=C:\Program Files\LibreOffice\program\soffice.com
```

## How it works

1. Uploads are saved under the run directory before Dify is called.
2. Dify runs the workflow in blocking mode; the browser polls run status.
3. On completion, the portal parses `outputs.text` (JSON → fenced → substring)
   and stores `final.json`, `response.json`, `output.txt`, `result.json`.
4. When a document is first opened, LibreOffice converts its DOCX to PDF
   (`--headless --convert-to pdf`) and the PDF is cached.
5. PyMuPDF builds a page-level sentence index from the PDF lines, then searches
   the finding's own quote/value/expected/found/assessment fields. It returns a
   sentence highlight, a line/cell fallback, and an optional exact-value inner
   box. Wrapped lines are merged into one sentence, including hyphenated breaks.
6. PDF.js renders the page; the sentence rectangle is drawn as an overlay, with
   a darker inner box for the exact value. If no match is found, the finding
   stays in the list and the UI shows the mapped-but-unlocated state.

Import mode skips steps 2–3: the uploaded result is saved as `final.json`,
counts are computed, and the run is marked `source: "import"`. The exact
uploaded JSON is kept as `source_result.json`.

After a run completes or is imported, a background warm-up converts non-proposal
documents to PDF, computes finding locations, extracts images in DOCX source
order, generates page thumbnails and writes `record.json` with original
filenames, sizes and SHA-256 hashes. If warm-up is still running, the first view
falls back to lazy preparation.

## API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/runs` | Upload documents and start a run |
| `POST` | `/api/runs/import` | Import `final.json` / `response.json` with documents (debug, no Dify call) |
| `GET` | `/api/runs/{id}` | Run status, final JSON, documents |
| `GET` | `/api/runs/{id}/documents` | Stored document list |
| `GET` | `/api/runs/{id}/documents/{role}/original` | Download original DOCX |
| `GET` | `/api/runs/{id}/documents/{role}/pdf` | Cached PDF (converts on demand) |
| `GET` | `/api/runs/{id}/documents/{role}/prep` | Page count, finding locations, headings |
| `GET` | `/api/runs/{id}/documents/{role}/thumbnails/{page}` | Pre-generated page thumbnail |
| `GET` | `/api/runs/{id}/images` | Image evidence manifest with local image URLs |
| `GET` | `/api/runs/{id}/images/{source}/{index}` | Extracted evidence image |
| `GET` | `/api/runs/{id}/record` | Original-file and image record with hashes |
| `POST` | `/api/runs/{id}/cancel` | Cancel a pending/running run |
| `POST` | `/api/runs/{id}/requeue` | Start a new attempt from the stored documents |
| `DELETE` | `/api/runs/{id}` | Delete one run and its files |
| `DELETE` | `/api/history` | Delete all runs |
| `GET` | `/api/history` | Recent runs |
| `GET` | `/api/health` | Dify connectivity |
| `GET` | `/api/runs/{id}/download?artifact=...` | Download response/output/result |

Document roles: `report_final`, `supporting_doc`, `proposal`, `history`.

Each run records `request_uuid` (stable across retries), `attempt`,
`requeued_from`, and the Dify `dify_run_id` / `dify_task_id` once available.

## Storage layout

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

## Notes and limits

- The A6 workflow currently returns `page: null` with
  `page_status: "unavailable_plugin_only"`. Page numbers are therefore
  **inferred** from the PDF text and labelled as such in the UI.
- LibreOffice pagination can differ slightly from Microsoft Word (font
  substitution). The generated PDF is the source of truth for the viewer.
- Scanned/image-only supporting documents have little text; event-record
  findings may show `Page not located` rather than a precise highlight.
- PDF.js is vendored under `src/ui/static/vendor/pdfjs/`; no CDN is used.
