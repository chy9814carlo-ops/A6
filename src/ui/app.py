"""FastAPI application — the A6(ollama) upload portal.

Run with:

    uvicorn ui.app:app --host 127.0.0.1 --port 8000

or after install (via ``pip install -e .``):

    python -m ui.startup
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, UploadFile, File, Form
from fastapi.responses import JSONResponse, HTMLResponse, FileResponse
from starlette.staticfiles import StaticFiles

from ui.config import (
    BASE_URL, API_KEY, DIFY_USER, TIMEOUT_SEC,
    MAX_FILE_SIZE_MB, UI_HOST, UI_PORT, RUNS_DIR,
)
from ui.jobs import JobManager
from ui.storage import RunStorage


# ── App & persistent stores ────────────────────────────────────────
app = FastAPI(title="A6 Report Portal")

storage = RunStorage(RUNS_DIR)
manager = JobManager(storage)

static_dir = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


# ── Helpers ────────────────────────────────────────────────────────
def _validate_docx(f: Optional[UploadFile], name: str) -> None:
    if f and not (f.filename or "").lower().endswith(".docx"):
        raise HTTPException(400, f"{name} must be a .docx file")


# ── Routes ─────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index():
    """Serve the upload form.  The HTML is fully self-contained (no Jinja2 tags)."""
    tpl = Path(__file__).parent / "templates" / "index.html"
    return HTMLResponse(content=tpl.read_text(encoding="utf-8"))


@app.post("/api/runs")
async def submit_run(
    report_document: UploadFile = File(None),
    report_proposal: UploadFile = File(None),
    supporting_doc: UploadFile = File(None),
    report_history: List[UploadFile] = File(default=[]),
    output_mode: str = Form("json"),
):
    _validate_docx(report_document, "report_document")
    _validate_docx(report_proposal, "report_proposal")
    _validate_docx(supporting_doc, "supporting_doc")
    for h in (report_history or []):
        _validate_docx(h, f"history file '{h.filename}'")

    files: list[tuple[bytes, str]] = []
    roles: list[str] = []

    if report_document and report_document.filename:
        files.append((await report_document.read(), report_document.filename))
        roles.append("report")
    if report_proposal and report_proposal.filename:
        files.append((await report_proposal.read(), report_proposal.filename))
        roles.append("proposal")
    if supporting_doc and supporting_doc.filename:
        files.append((await supporting_doc.read(), supporting_doc.filename))
        roles.append("supporting")
    for hist in (report_history or []):
        if hist and hist.filename:
            files.append((await hist.read(), hist.filename))
            roles.append("history")

    if not files:
        raise HTTPException(400, "At least one file must be uploaded.")

    run_id = manager.submit(files, roles, output_mode)
    return {"run_id": run_id}


@app.get("/api/runs/{run_id}")
async def get_run(run_id: str):
    info: Dict[str, Any] = storage.get(run_id) or {}
    out = dict(info)

    ct: float = float(out.get("created_at", 0)) if out.get("created_at") else 0
    if ct > 0:
        out["elapsed_sec"] = round(time.time() - ct, 1)

    # Attach parsed result & metadata
    rp = storage.base / run_id / "result.json"
    if rp.exists():
        with open(rp, encoding="utf-8") as fh:
            out["result"] = json.load(fh)

    mp = storage.base / run_id / "output_meta.json"
    if mp.exists():
        with open(mp, encoding="utf-8") as fh:
            out["meta"] = json.load(fh)

    # Attach workflow summary (lean view of full response)
    resp_path = storage.base / run_id / "response.json"
    if resp_path.exists():
        try:
            with open(resp_path, encoding="utf-8") as fh:
                body = json.load(fh)
            data = (body or {}).get("data") or {}
            out["_workflow"] = {
                "run_id": data.get("id"),
                "status": data.get("status"),
                "elapsed_time": data.get("elapsed_time"),
                "total_tokens": data.get("total_tokens"),
                "error": data.get("error"),
            }
        except Exception:
            pass

    # Helper status messages per phase
    status = out.get("status", "")
    hints = {
        "pending":   "Waiting to start …",
        "uploading": "Uploading files to Dify …",
        "running":   "Workflow executing on local Ollama …",
        "parsing":   "Parsing workflow output …",
        "completed": None,
        "failed":    out.get("detail"),
        "cancelled": "The run was cancelled.",
    }
    if status in hints:
        hint = hints[status]
        if hint:
            out["hint"] = hint

    return JSONResponse(content=out)


@app.post("/api/runs/{run_id}/cancel")
async def cancel_run(run_id: str):
    info = storage.get(run_id)
    if not info:
        raise HTTPException(404, "Run not found.")
    status = info.get("status", "")
    if status in ("pending", "uploading"):
        storage.update(run_id, status="cancelled")
        return {"ok": True}
    return {"ok": False, "reason": f"cannot cancel a {status} run"}


@app.get("/api/history")
async def list_history(limit: int = 50):
    runs = storage.list_runs(limit=limit)
    return {"runs": runs}


@app.get("/api/health")
async def health_check():
    try:
        import requests as _req
        r = _req.get(
            f"{BASE_URL}/info",
            headers={"Authorization": f"Bearer {API_KEY}"},
            timeout=10,
        )
        if r.status_code == 200:
            d = r.json()
            return JSONResponse(content={
                "status": "ok",
                "app_name": d.get("name"),
                "workflow_mode": d.get("mode"),
            })
    except Exception:
        pass
    return JSONResponse(content={"status": "unavailable"})


@app.get("/api/runs/{run_id}/download")
async def download_artifact(
    run_id: str,
    artifact: str = "output.txt",
):
    """Download a saved artifact as a file."""
    safe_name = Path(artifact).name  # strip directory traversal
    p = storage.base / run_id / safe_name
    if not p.exists():
        raise HTTPException(404, f"Artifact '{safe_name}' not found.")
    return FileResponse(str(p), filename=safe_name)


# ── Startup ───────────────────────────────────────────────────────
@app.on_event("startup")
async def _on_startup():
    storage.base.mkdir(parents=True, exist_ok=True)


def main() -> None:
    """Entry point for ``pip install -e .``."""
    import uvicorn
    print(f"Starting A6(ollama) portal on http://{UI_HOST}:{UI_PORT}/")
    uvicorn.run(
        "ui.app:app",
        host=UI_HOST,
        port=UI_PORT,
        log_level="info",
    )


if __name__ == "__main__":
    main()
