"""FastAPI application — the A6(ollama) upload portal."""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Query
from fastapi.responses import JSONResponse, HTMLResponse, FileResponse
from starlette.staticfiles import StaticFiles

from ui import documents
from ui.config import (
    BASE_URL, API_KEY, DIFY_USER, TIMEOUT_SEC,
    MAX_FILE_SIZE_MB, UI_HOST, UI_PORT, RUNS_DIR, SOFFICE_PATH,
)
from ui.jobs import JobManager
from ui.parsing import extract_output
from ui.storage import RunStorage


app = FastAPI(title="A6 Report Portal")

storage = RunStorage(RUNS_DIR)
manager = JobManager(storage)

static_dir = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


def _asset_version() -> str:
    """mtime-based cache buster for style.css / app.js."""
    stamps = []
    for name in ("style.css", "app.js"):
        path = static_dir / name
        if path.exists():
            stamps.append(int(path.stat().st_mtime))
    return str(max(stamps) if stamps else int(time.time()))

_ACTIVE = {"pending", "uploading", "running", "parsing"}
_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_DIFY_ROLE = {
    "report_final": "report",
    "supporting_doc": "supporting",
    "proposal": "proposal",
    "history": "history",
}
_REQUEUE_LOCK = threading.Lock()


# ── Helpers ────────────────────────────────────────────────────────
def _validate_docx(f: Optional[UploadFile], name: str) -> None:
    if f and not (f.filename or "").lower().endswith(".docx"):
        raise HTTPException(400, f"{name} must be a .docx file")


def _run_dir(run_id: str) -> Path:
    return storage.base / run_id


def _start_workflow_run(
    uploads: list[tuple[str, str, bytes, str]],
    output_mode: str,
    *,
    request_uuid: str | None = None,
    attempt: int = 1,
    requeued_from: str | None = None,
) -> tuple[str, str]:
    """Create a run from stored uploads and submit it to the workflow."""
    run_id = storage.new_run_id()
    request_uuid = request_uuid or str(uuid.uuid4())
    storage.create_run(
        run_id,
        request_uuid=request_uuid,
        attempt=attempt,
        requeued_from=requeued_from,
    )
    run_dir = _run_dir(run_id)

    files: list[tuple[bytes, str]] = []
    roles: list[str] = []
    for role, filename, data, dify_role in uploads:
        documents.save_upload(run_dir, role, filename, data)
        files.append((data, filename))
        roles.append(dify_role)

    docs = documents.list_documents(run_dir)
    storage.update(
        run_id,
        files=[d.get("filename") for d in docs],
        doc_count=len(docs),
    )
    manager.submit(run_id, files, roles, output_mode)
    return run_id, request_uuid


# ── Routes ─────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index():
    tpl = Path(__file__).parent / "templates" / "index.html"
    html = tpl.read_text(encoding="utf-8")
    version = _asset_version()
    html = html.replace("/static/style.css", f"/static/style.css?v={version}")
    html = html.replace("/static/app.js", f"/static/app.js?v={version}")
    return HTMLResponse(
        content=html,
        headers={"Cache-Control": "no-store, max-age=0"},
    )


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

    uploads: list[tuple[str, str, bytes, str]] = []
    # (document role, filename, bytes, Dify role)
    if report_document and report_document.filename:
        uploads.append(("report_final", report_document.filename,
                        await report_document.read(), "report"))
    if report_proposal and report_proposal.filename:
        uploads.append(("proposal", report_proposal.filename,
                        await report_proposal.read(), "proposal"))
    if supporting_doc and supporting_doc.filename:
        uploads.append(("supporting_doc", supporting_doc.filename,
                        await supporting_doc.read(), "supporting"))
    for hist in (report_history or []):
        if hist and hist.filename:
            uploads.append(("history", hist.filename, await hist.read(), "history"))

    if not uploads:
        raise HTTPException(400, "At least one file must be uploaded.")

    run_id, request_uuid = _start_workflow_run(uploads, output_mode)
    return {"run_id": run_id, "request_uuid": request_uuid, "attempt": 1}


@app.post("/api/runs/import")
async def import_run(
    result_file: UploadFile = File(...),
    report_document: UploadFile = File(None),
    report_proposal: UploadFile = File(None),
    supporting_doc: UploadFile = File(None),
    report_history: List[UploadFile] = File(default=[]),
):
    """Create a completed run from an existing final.json / Dify response.json."""
    if not (result_file.filename or "").lower().endswith(".json"):
        raise HTTPException(400, "result_file must be a .json file")

    raw = await result_file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(413, "result_file must be 5 MB or smaller")

    try:
        payload = json.loads(raw)
    except Exception as exc:
        raise HTTPException(400, f"result_file is not valid JSON: {exc}")
    if not isinstance(payload, dict):
        raise HTTPException(400, "result_file must contain a JSON object")

    if isinstance(payload.get("findings"), list):
        final = payload
    else:
        final, _text, note = extract_output(payload)
        if final is None:
            raise HTTPException(
                400,
                "JSON contains no findings array and is not a parseable Dify response: "
                + str(note.get("error") or ""),
            )
    if not isinstance(final.get("findings"), list):
        raise HTTPException(400, "workflow result must contain a findings array")

    _validate_docx(report_document, "report_document")
    _validate_docx(report_proposal, "report_proposal")
    _validate_docx(supporting_doc, "supporting_doc")
    for h in (report_history or []):
        _validate_docx(h, f"history file '{h.filename}'")

    uploads: list[tuple[str, str, bytes]] = []
    if report_document and report_document.filename:
        uploads.append(("report_final", report_document.filename,
                        await report_document.read()))
    if report_proposal and report_proposal.filename:
        uploads.append(("proposal", report_proposal.filename,
                        await report_proposal.read()))
    if supporting_doc and supporting_doc.filename:
        uploads.append(("supporting_doc", supporting_doc.filename,
                        await supporting_doc.read()))
    for hist in (report_history or []):
        if hist and hist.filename:
            uploads.append(("history", hist.filename, await hist.read()))

    run_id = storage.new_run_id()
    request_uuid = str(uuid.uuid4())
    storage.create_run(run_id, request_uuid=request_uuid, attempt=1)
    run_dir = _run_dir(run_id)
    for role, filename, data in uploads:
        documents.save_upload(run_dir, role, filename, data)

    (run_dir / "source_result.json").write_bytes(raw)
    storage.save_final(run_id, final)
    (run_dir / "output.txt").write_text(
        json.dumps(final, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    storage.save_meta(
        run_id,
        {
            "parsed": True,
            "parser": "imported",
            "source": result_file.filename,
            "chars": len(raw),
            "error": None,
            "output_keys": [],
            "attempts": [],
        },
    )

    findings = [f for f in (final.get("findings") or []) if isinstance(f, dict)]
    errors = sum(1 for f in findings if f.get("severity") == "error")
    warnings = sum(1 for f in findings if f.get("severity") == "warning")
    result = {
        "parsed": True,
        "output_type": "dict",
        "findings": len(findings),
        "errors": errors,
        "warnings": warnings,
        "overall": final.get("overall", {}),
    }
    coverage = final.get("coverage") or {}
    if coverage:
        result["not_verified"] = coverage.get("not_verified", [])
    storage.save_result(run_id, result)

    docs = documents.list_documents(run_dir)
    storage.update(
        run_id,
        status="completed",
        source="import",
        imported_from=result_file.filename,
        finding_count=len(findings),
        error_count=errors,
        warning_count=warnings,
        doc_count=len(docs),
        files=[d.get("filename") for d in docs],
        detail=f"Imported workflow result — {len(findings)} findings",
    )
    threading.Thread(
        target=documents.warm_run,
        args=(storage, run_id, "import", result_file.filename),
        daemon=True,
    ).start()
    return {"run_id": run_id, "request_uuid": request_uuid, "attempt": 1}


@app.get("/api/runs/{run_id}")
async def get_run(run_id: str):
    info: Dict[str, Any] = storage.get(run_id) or {}
    if not info:
        raise HTTPException(404, "Run not found.")
    out = dict(info)

    ct = float(out.get("created_at", 0)) if out.get("created_at") else 0
    if ct > 0:
        out["elapsed_sec"] = round(time.time() - ct, 1)

    run_dir = _run_dir(run_id)

    for name, key in (("result.json", "result"), ("output_meta.json", "meta"),
                      ("final.json", "final")):
        p = run_dir / name
        if p.exists():
            try:
                out[key] = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass

    resp_path = run_dir / "response.json"
    out["has_response"] = resp_path.exists()
    if resp_path.exists():
        try:
            body = json.loads(resp_path.read_text(encoding="utf-8"))
            body = body if isinstance(body, dict) else {}
            data = body.get("data") or {}
            data = data if isinstance(data, dict) else {}
            workflow_error = data.get("error") or body.get("error")
            workflow_status = data.get("status")
            if not workflow_status and body.get("error"):
                workflow_status = "failed"
            out["_workflow"] = {
                "run_id": data.get("id") or body.get("workflow_run_id"),
                "status": workflow_status,
                "elapsed_time": data.get("elapsed_time"),
                "total_tokens": data.get("total_tokens"),
                "error": workflow_error,
            }
            out["workflow_status"] = out.get("workflow_status") or workflow_status
            out["workflow_error"] = out.get("workflow_error") or workflow_error
        except Exception:
            pass

    out["documents"] = documents.list_documents(run_dir)

    status = out.get("status", "")
    hints = {
        "pending": "Waiting to start …",
        "uploading": "Uploading files to Dify …",
        "running": "Workflow executing on local Ollama …",
        "parsing": "Parsing workflow output …",
        "completed": None,
        "failed": out.get("detail"),
        "cancelled": "The run was cancelled.",
    }
    if status in hints and hints[status]:
        out["hint"] = hints[status]

    return JSONResponse(content=out)


@app.get("/api/runs/{run_id}/documents")
async def list_run_documents(run_id: str):
    if not storage.get(run_id):
        raise HTTPException(404, "Run not found.")
    return {"documents": documents.list_documents(_run_dir(run_id))}


@app.get("/api/runs/{run_id}/documents/{role}/original")
async def download_original(run_id: str, role: str, index: int = Query(1)):
    entry = documents.get_document(_run_dir(run_id), role, index)
    if not entry:
        raise HTTPException(404, "Document not found.")
    path = _run_dir(run_id) / entry["original"]
    if not path.exists():
        raise HTTPException(404, "Original document file missing.")
    return FileResponse(str(path), media_type=_DOCX_MIME,
                        filename=entry.get("filename") or path.name)


@app.get("/api/runs/{run_id}/documents/{role}/pdf")
async def download_pdf(run_id: str, role: str, index: int = Query(1)):
    try:
        entry = documents.ensure_pdf(_run_dir(run_id), role, index)
    except Exception as exc:
        raise HTTPException(500, f"PDF conversion failed: {type(exc).__name__}: {exc}")
    path = _run_dir(run_id) / entry["pdf"]
    return FileResponse(
        str(path),
        media_type="application/pdf",
        filename=f"{role}.pdf",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.get("/api/runs/{run_id}/documents/{role}/thumbnails/{page}")
async def document_thumbnail(
    run_id: str,
    role: str,
    page: int,
    index: int = Query(1),
):
    run_dir = _run_dir(run_id)
    path = run_dir / "thumbnails" / f"{role}_{index:03d}" / f"{page:03d}.jpg"
    if not path.exists():
        raise HTTPException(404, "Thumbnail not generated.")
    return FileResponse(
        str(path),
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.get("/api/runs/{run_id}/images")
async def run_images(run_id: str):
    if not storage.get(run_id):
        raise HTTPException(404, "Run not found.")
    run_dir = _run_dir(run_id)
    manifest_path = run_dir / "images.json"
    if not manifest_path.exists():
        final_path = run_dir / "final.json"
        final = {}
        if final_path.exists():
            try:
                final = json.loads(final_path.read_text(encoding="utf-8"))
            except Exception:
                final = {}
        documents.extract_images(run_dir, final)
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        payload = {"photos": []}
    for photo in payload.get("photos") or []:
        if photo.get("local_path"):
            photo["url"] = (
                f"/api/runs/{run_id}/images/"
                f"{photo.get('source')}/{photo.get('source_index')}"
            )
    return payload


@app.get("/api/runs/{run_id}/images/{source}/{image_index}")
async def run_image(run_id: str, source: str, image_index: int):
    run_dir = _run_dir(run_id)
    manifest_path = run_dir / "images.json"
    if not manifest_path.exists():
        raise HTTPException(404, "Image manifest not found.")
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    match = next(
        (
            photo for photo in (payload.get("photos") or [])
            if str(photo.get("source")) == source
            and int(photo.get("source_index") or 0) == image_index
        ),
        None,
    )
    if not match or not match.get("local_path"):
        raise HTTPException(404, "Image not extracted.")
    path = run_dir / match["local_path"]
    if not path.exists():
        raise HTTPException(404, "Image file missing.")
    return FileResponse(
        str(path),
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.get("/api/runs/{run_id}/record")
async def run_record(run_id: str):
    path = _run_dir(run_id) / "record.json"
    if not path.exists():
        raise HTTPException(404, "Record not ready.")
    return FileResponse(str(path), media_type="application/json")


@app.get("/api/runs/{run_id}/documents/{role}/prep")
async def document_prep(run_id: str, role: str, index: int = Query(1)):
    if not storage.get(run_id):
        raise HTTPException(404, "Run not found.")
    try:
        return documents.prepare_document(_run_dir(run_id), role, index)
    except Exception as exc:
        raise HTTPException(500, f"{type(exc).__name__}: {exc}")


@app.post("/api/runs/{run_id}/cancel")
async def cancel_run(run_id: str):
    info = storage.get(run_id)
    if not info:
        raise HTTPException(404, "Run not found.")
    status = info.get("status", "")
    if status in _ACTIVE:
        storage.update(run_id, status="cancelled")
        return {"ok": True}
    return {"ok": False, "reason": f"cannot cancel a {status} run"}


@app.post("/api/runs/{run_id}/requeue")
async def requeue_run(run_id: str):
    with _REQUEUE_LOCK:
        info = storage.get(run_id)
        if not info:
            raise HTTPException(404, "Run not found.")

        status = str(info.get("status") or "")
        if status in _ACTIVE:
            raise HTTPException(409, "Cannot requeue a run that is still active.")
        if info.get("source") == "import":
            raise HTTPException(400, "Imported results cannot be requeued.")

        request_uuid = str(info.get("request_uuid") or "") or str(uuid.uuid4())
        try:
            attempt = int(info.get("attempt") or 1)
        except (TypeError, ValueError):
            attempt = 1

        active = next(
            (
                entry for entry in storage.list_runs()
                if entry.get("request_uuid") == request_uuid
                and entry.get("status") in _ACTIVE
            ),
            None,
        )
        if active:
            raise HTTPException(
                409,
                f"Request already has an active attempt: {active.get('run_id')}.",
            )

        attempts = [attempt]
        for entry in storage.list_runs():
            if entry.get("request_uuid") != request_uuid:
                continue
            try:
                attempts.append(int(entry.get("attempt") or 1))
            except (TypeError, ValueError):
                pass
        attempt = max(attempts)

        run_dir = _run_dir(run_id)
        docs = documents.list_documents(run_dir)
        if not docs:
            raise HTTPException(409, "No documents are stored for this run.")

        uploads: list[tuple[str, str, bytes, str]] = []
        for doc in docs:
            role = str(doc.get("role") or "")
            dify_role = _DIFY_ROLE.get(role)
            if not dify_role:
                continue
            path = run_dir / str(doc.get("original") or "")
            if not path.is_file():
                raise HTTPException(
                    409,
                    f"Original document is missing: {doc.get('filename') or role}.",
                )
            uploads.append((
                role,
                str(doc.get("filename") or path.name),
                path.read_bytes(),
                dify_role,
            ))

        if not uploads:
            raise HTTPException(409, "No uploadable documents are stored for this run.")

        new_id, request_uuid = _start_workflow_run(
            uploads,
            str(info.get("output_mode") or "json"),
            request_uuid=request_uuid,
            attempt=attempt + 1,
            requeued_from=run_id,
        )
    return {"run_id": new_id, "request_uuid": request_uuid, "attempt": attempt + 1}


@app.delete("/api/runs/{run_id}")
async def delete_run(run_id: str):
    info = storage.get(run_id)
    if not info:
        raise HTTPException(404, "Run not found.")
    if info.get("status") in _ACTIVE:
        raise HTTPException(409, "Cannot delete a running run.")
    storage.delete_run(run_id)
    return {"ok": True}


@app.delete("/api/history")
async def clear_history():
    active = [e for e in storage.list_runs() if e.get("status") in _ACTIVE]
    if active:
        raise HTTPException(409, "Cannot clear history while a run is active.")
    count = storage.clear()
    return {"ok": True, "deleted": count}


@app.get("/api/history")
async def list_history(limit: int = 50):
    return {"runs": storage.list_runs(limit=limit)}


@app.get("/api/health")
async def health_check():
    payload = {
        "status": "unavailable",
        "app_name": None,
        "workflow_mode": None,
        "static_dir": str(static_dir),
        "style_exists": (static_dir / "style.css").is_file(),
        "app_js_exists": (static_dir / "app.js").is_file(),
        "asset_version": _asset_version(),
        "runs_dir": str(RUNS_DIR),
        "soffice_path": SOFFICE_PATH,
        "soffice_exists": Path(SOFFICE_PATH).is_file(),
        "cwd": str(Path.cwd()),
    }
    try:
        import requests as _req
        r = _req.get(
            f"{BASE_URL}/info",
            headers={"Authorization": f"Bearer {API_KEY}"},
            timeout=10,
        )
        if r.status_code == 200:
            d = r.json()
            payload.update(
                status="ok",
                app_name=d.get("name"),
                workflow_mode=d.get("mode"),
            )
    except Exception:
        pass
    return JSONResponse(content=payload)


@app.get("/api/runs/{run_id}/download")
async def download_artifact(run_id: str, artifact: str = "output.txt"):
    safe_name = Path(artifact).name
    p = _run_dir(run_id) / safe_name
    if not p.exists():
        raise HTTPException(404, f"Artifact '{safe_name}' not found.")
    return FileResponse(str(p), filename=safe_name)


# ── Startup / entry point ─────────────────────────────────────────
@app.on_event("startup")
async def _on_startup():
    storage.base.mkdir(parents=True, exist_ok=True)


def main() -> None:
    import uvicorn
    print(f"Starting A6(ollama) portal on http://{UI_HOST}:{UI_PORT}/")
    uvicorn.run("ui.app:app", host=UI_HOST, port=UI_PORT, log_level="info")


if __name__ == "__main__":
    main()
