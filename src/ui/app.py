"""FastAPI application — the A6(ollama) upload portal."""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Path as PathParam, Query
from fastapi.responses import JSONResponse, HTMLResponse, FileResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.staticfiles import StaticFiles

from ui import documents
from ui import report_export
from ui.config import (
    BASE_URL, API_KEY, DIFY_USER, TIMEOUT_SEC,
    MAX_FILE_SIZE_MB, UI_HOST, UI_PORT, RUNS_DIR, SOFFICE_PATH,
)
from ui.jobs import JobManager
from ui.parsing import extract_output
from ui.storage import RunStorage


_OPENAPI_TAGS = [
    {
        "name": "Portal",
        "description": "Web UI shell served by FastAPI with cache-busted static assets.",
    },
    {
        "name": "Runs",
        "description": (
            "Submit `.docx` packages to the A6 Dify workflow (`A6v0.2.0` / `A6(ollama)`), "
            "import saved JSON results for offline debugging, poll status, cancel, requeue, or delete runs."
        ),
    },
    {
        "name": "Documents",
        "description": (
            "Access stored source `.docx` files, LibreOffice-converted PDFs, page thumbnails, "
            "and PyMuPDF sentence/per-evidence finding location payloads (`prep.json`, `PREP_VERSION=14`)."
        ),
    },
    {
        "name": "Evidence & Artifacts",
        "description": (
            "Inspect extracted DOCX evidence images, provenance records (`record.json` with SHA-256 hashes), "
            "and downloadable raw workflow artifacts (`output.txt`, `response.json`, `final.json`, `result.json`)."
        ),
    },
    {
        "name": "History & Health",
        "description": "Manage the recent run ledger and inspect Dify connectivity and LibreOffice availability.",
    },
]

app = FastAPI(
    title="A6 Report Portal",
    version="0.1.0",
    description=(
        "FastAPI portal for submitting `.docx` operational report packages to the local "
        "**A6 (`A6v0.2.0` / `A6(ollama)`)** Dify workflow, polling run progress, and reviewing "
        "rule-grouped findings with LibreOffice PDF conversion, cross-page/per-evidence sentence "
        "highlighting, and extracted image evidence."
    ),
    openapi_tags=_OPENAPI_TAGS,
)


def _patch_binary_file_schemas(node: Any) -> None:
    """Convert OpenAPI 3.1 contentMediaType file schemas to format=binary for Swagger UI."""
    if isinstance(node, dict):
        if node.get("type") == "string" and node.get("contentMediaType") == "application/octet-stream":
            node.pop("contentMediaType", None)
            node["format"] = "binary"
        for val in node.values():
            _patch_binary_file_schemas(val)
    elif isinstance(node, list):
        for item in node:
            _patch_binary_file_schemas(item)


_orig_openapi = app.openapi


def _custom_openapi() -> Dict[str, Any]:
    if app.openapi_schema:
        return app.openapi_schema
    schema = _orig_openapi()
    _patch_binary_file_schemas(schema)
    app.openapi_schema = schema
    return schema


app.openapi = _custom_openapi  # type: ignore[method-assign]


# ── OpenAPI response models (extra fields preserved) ───────────────

class _OpenModel(BaseModel):
    model_config = ConfigDict(extra="allow")


class ErrorResponse(_OpenModel):
    detail: str = Field(..., description="Human-readable error detail.")


class RunSubmitResponse(_OpenModel):
    run_id: str = Field(..., description="Unique run identifier (`<unix_ts>-<8hex>`).", examples=["1765790100-a1b2c3d4"])
    request_uuid: str = Field(..., description="Stable request UUID preserved across requeue attempts.", examples=["550e8400-e29b-41d4-a716-446655440000"])
    attempt: int = Field(..., description="1-based attempt counter for this `request_uuid`.", examples=[1])


class DocumentEntry(_OpenModel):
    role: str = Field(..., description="Document role: `report_final`, `supporting_doc`, `proposal`, or `history`.")
    index: int = Field(1, description="1-based document index (used for multiple `history` documents).")
    filename: str = Field(..., description="Original uploaded filename.")
    original: str = Field(..., description="Run-relative path to the stored `.docx` file.")
    pdf: Optional[str] = Field(None, description="Run-relative path to the cached PDF once converted.")
    pages: Optional[int] = Field(None, description="Converted PDF page count, if available.")
    size: Optional[int] = Field(None, description="Original file size in bytes.")
    status: Optional[str] = Field(None, description="Conversion status (e.g. `uploaded`, `ready`).")


class DocumentListResponse(_OpenModel):
    documents: List[DocumentEntry] = Field(default_factory=list, description="Stored documents for the run.")


class WorkflowSummary(_OpenModel):
    run_id: Optional[str] = Field(None, description="Dify workflow run ID.")
    status: Optional[str] = Field(None, description="Dify workflow execution status (e.g. `succeeded`, `failed`).")
    elapsed_time: Optional[float] = Field(None, description="Dify workflow execution duration in seconds.")
    total_tokens: Optional[int] = Field(None, description="Total LLM tokens reported by Dify.")
    error: Optional[Any] = Field(None, description="Workflow error message or object, if failed.")


class RunSummary(_OpenModel):
    run_id: str = Field(..., description="Unique run identifier.")
    request_uuid: Optional[str] = Field(None, description="Stable request UUID shared across requeue attempts.")
    attempt: int = Field(1, description="1-based attempt counter.")
    requeued_from: Optional[str] = Field(None, description="Previous `run_id` if created via requeue.")
    dify_run_id: Optional[str] = Field(None, description="Dify `workflow_run_id` once returned.")
    dify_task_id: Optional[str] = Field(None, description="Dify `task_id` once returned.")
    created_at: Optional[float] = Field(None, description="Unix timestamp when the run was created.")
    status: str = Field(..., description="Portal run status: `pending`, `uploading`, `running`, `parsing`, `completed`, `failed`, or `cancelled`.")
    source: Optional[str] = Field("workflow", description="Run origin: `workflow` or `import`.")
    files: List[str] = Field(default_factory=list, description="Original filenames attached to this run.")
    doc_count: Optional[int] = Field(None, description="Number of stored documents.")
    output_mode: Optional[str] = Field(None, description="Requested workflow `output_mode` (`json` or `human`).")
    finding_count: Optional[int] = Field(0, description="Total findings count once parsed.")
    error_count: Optional[int] = Field(None, description="Count of findings with `severity == 'error'`.")
    warning_count: Optional[int] = Field(None, description="Count of findings with `severity == 'warning'`.")
    parse_error: Optional[str] = Field("", description="Output parser or runtime error message.")
    detail: Optional[Any] = Field(None, description="Short human-readable status or failure summary.")
    workflow_status: Optional[str] = Field(None, description="Dify workflow status.")
    workflow_error: Optional[Any] = Field(None, description="Dify workflow error detail.")


class RunDetailResponse(RunSummary):
    elapsed_sec: Optional[float] = Field(None, description="Seconds elapsed since `created_at`.")
    result: Optional[Dict[str, Any]] = Field(None, description="Contents of `result.json` (summary counts and parse metadata).")
    meta: Optional[Dict[str, Any]] = Field(None, description="Contents of `output_meta.json` (parser trace).")
    final: Optional[Dict[str, Any]] = Field(None, description="Parsed `a6.full.v2` workflow payload (`final.json`).")
    has_response: bool = Field(False, description="Whether raw `response.json` exists on disk.")
    workflow: Optional[WorkflowSummary] = Field(
        None,
        alias="_workflow",
        description="Summary of the Dify workflow execution parsed from `response.json`.",
    )
    documents: List[DocumentEntry] = Field(default_factory=list, description="Stored document manifest entries.")
    hint: Optional[str] = Field(None, description="UI progress/status hint for non-completed runs.")


class EvidenceLocation(_OpenModel):
    evidence_index: int = Field(..., description="0-based index into the finding's `evidence[]` array.")
    section: str = Field("", description="Section label from the evidence entry.")
    page: Optional[int] = Field(None, description="1-based inferred PDF page number, or `null` if unlocated.")
    rects: List[List[float]] = Field(default_factory=list, description="Normalized `[x0, y0, x1, y1]` highlight rectangles (0..1).")
    value_rects: List[List[float]] = Field(default_factory=list, description="Normalized inner highlight rectangles for exact values.")
    match_status: str = Field("not_found", description="Match quality: `exact`, `compact`, `approximate`, `section`, or `not_found`.")
    highlight_mode: str = Field("line", description="Highlight granularity: `sentence`, `cell`, `line`, or `section`.")
    matched_text: str = Field("", description="PDF text matched for this evidence entry.")
    multi_page: bool = Field(False, description="True when the matched quote spans consecutive pages.")
    split_across_cells: bool = Field(False, description="True when matched tokens span table cells.")


class FindingLocation(_OpenModel):
    finding_index: int = Field(..., description="0-based index into `final.json` `findings[]`.")
    check: Optional[str] = Field(None, description="Rule ID (e.g. `A5`, `B7`, `F15`).")
    severity: Optional[str] = Field(None, description="Finding severity (`error` or `warning`).")
    page: Optional[int] = Field(None, description="Primary 1-based inferred PDF page number.")
    rects: List[List[float]] = Field(default_factory=list, description="Primary normalized `[x0, y0, x1, y1]` highlight rectangles.")
    value_rects: List[List[float]] = Field(default_factory=list, description="Primary normalized exact-value highlight rectangles.")
    match_status: str = Field("not_found", description="Primary match quality.")
    highlight_mode: str = Field("line", description="Primary highlight mode.")
    matched_text: str = Field("", description="Primary matched PDF text.")
    term: str = Field("", description="Search term that produced the match.")
    value_text: str = Field("", description="Matched exact value text, if any.")
    multi_page: bool = Field(False, description="True when the match spans pages.")
    split_across_cells: bool = Field(False, description="True when the match spans table cells.")
    evidence_locations: List[EvidenceLocation] = Field(default_factory=list, description="Per-evidence location results for this role.")


class DocumentPrepResponse(_OpenModel):
    role: str = Field(..., description="Document role.")
    index: int = Field(1, description="1-based document index.")
    version: int = Field(..., description="Locator cache version (`PREP_VERSION`).", examples=[14])
    status: Optional[str] = Field(None, description="PDF conversion status.")
    pages: int = Field(..., description="Total PDF pages.")
    findings: List[FindingLocation] = Field(default_factory=list, description="Located findings mapped to this document.")
    headings: List[Dict[str, Any]] = Field(default_factory=list, description="Detected section headings with page coordinates.")


class ImageEvidenceManifest(_OpenModel):
    photos: List[Dict[str, Any]] = Field(default_factory=list, description="Extracted evidence photos with KPI/milestone mapping and local `url`.")
    excluded: List[Dict[str, Any]] = Field(default_factory=list, description="Excluded images reported by the workflow.")
    unmapped: List[Dict[str, Any]] = Field(default_factory=list, description="Unmapped images reported by the workflow.")
    source_summary: Dict[str, Any] = Field(default_factory=dict, description="Summary counts per image source.")


class RunRecordResponse(_OpenModel):
    run_id: str = Field(..., description="Run identifier.")
    request_uuid: Optional[str] = Field(None, description="Stable request UUID.")
    attempt: Optional[int] = Field(None, description="Attempt counter.")
    requeued_from: Optional[str] = Field(None, description="Prior run ID if requeued.")
    dify_run_id: Optional[str] = Field(None, description="Dify workflow run ID.")
    dify_task_id: Optional[str] = Field(None, description="Dify task ID.")
    source: str = Field("workflow", description="`workflow` or `import`.")
    result_source: Optional[str] = Field(None, description="Original imported JSON filename, when `source == 'import'`.")
    created_at: Optional[float] = Field(None, description="Unix timestamp.")
    status: Optional[str] = Field(None, description="Run status.")
    originals: List[Dict[str, Any]] = Field(default_factory=list, description="Original uploaded files with byte size and SHA-256 hash.")
    images: List[Dict[str, Any]] = Field(default_factory=list, description="Extracted image records.")
    excluded_images: List[Dict[str, Any]] = Field(default_factory=list, description="Excluded image records.")


class CancelResponse(_OpenModel):
    ok: bool = Field(..., description="Whether the active run was marked cancelled.")
    reason: Optional[str] = Field(None, description="Reason when `ok` is `false`.")


class DeleteResponse(_OpenModel):
    ok: bool = Field(True, description="Operation success flag.")


class ClearHistoryResponse(_OpenModel):
    ok: bool = Field(True, description="Operation success flag.")
    deleted: int = Field(..., description="Number of run records deleted.")


class HistoryResponse(_OpenModel):
    runs: List[RunSummary] = Field(default_factory=list, description="Recent runs sorted newest first.")


class HealthResponse(_OpenModel):
    status: str = Field(..., description="`ok` when Dify `/info` responds HTTP 200, otherwise `unavailable`.")
    app_name: Optional[str] = Field(None, description="Dify application name reported by `/v1/info`.")
    workflow_mode: Optional[str] = Field(None, description="Dify application mode (e.g. `workflow`).")
    static_dir: str = Field(..., description="Resolved path to static assets directory.")
    style_exists: bool = Field(..., description="Whether `static/style.css` exists.")
    app_js_exists: bool = Field(..., description="Whether `static/app.js` exists.")
    asset_version: str = Field(..., description="mtime-based static asset cache-buster token.")
    runs_dir: str = Field(..., description="Resolved path to the runs storage directory.")
    soffice_path: str = Field(..., description="Configured LibreOffice console binary path.")
    soffice_exists: bool = Field(..., description="Whether `SOFFICE_PATH` exists on disk.")
    cwd: str = Field(..., description="Current process working directory.")

storage = RunStorage(RUNS_DIR)
manager = JobManager(storage)

static_dir = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


def _asset_version() -> str:
    """mtime-based cache buster for style.css / app.js / finding_popover.js."""
    stamps = []
    for name in ("style.css", "app.js", "finding_popover.js"):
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

@app.get(
    "/",
    response_class=HTMLResponse,
    tags=["Portal"],
    summary="Serve portal web UI",
    description="Return the single-page A6 portal HTML with mtime cache-busted static CSS/JS links.",
)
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


@app.post(
    "/api/runs",
    tags=["Runs"],
    summary="Submit documents for workflow review",
    description=(
        "Upload one or more `.docx` files via `multipart/form-data`, store the originals on disk, "
        "and start a background Dify workflow run (`blocking` mode). At least one `.docx` file is required."
    ),
    responses={
        200: {"model": RunSubmitResponse, "description": "Workflow run queued."},
        400: {"model": ErrorResponse, "description": "Non-`.docx` file supplied or no files uploaded."},
    },
)
async def submit_run(
    report_document: UploadFile = File(
        None,
        description="Current operational report (`.docx`, required in UI; mapped to `report_final`).",
    ),
    report_proposal: UploadFile = File(
        None,
        description="Signed agreement or proposal (`.docx`, optional; mapped to `proposal`).",
    ),
    supporting_doc: UploadFile = File(
        None,
        description="Supporting evidence / photo schedules (`.docx`, optional; mapped to `supporting_doc`).",
    ),
    report_history: List[UploadFile] = File(
        default=[],
        description="Zero or more previous operational reports (`.docx`, optional; mapped to `history`).",
    ),
    output_mode: str = Form(
        "json",
        description="Workflow output mode forwarded to Dify (`json` or `human`).",
        examples=["json", "human"],
    ),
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


@app.post(
    "/api/runs/import",
    tags=["Runs"],
    summary="Import saved workflow result (debug)",
    description=(
        "Create a completed run offline from an existing `final.json` or full Dify `response.json` "
        "(up to 5 MB) plus optional `.docx` documents, without calling Dify. Triggers background "
        "PDF conversion, image extraction, thumbnail generation, and finding location warm-up."
    ),
    responses={
        200: {"model": RunSubmitResponse, "description": "Imported run created."},
        400: {"model": ErrorResponse, "description": "Invalid JSON, missing `findings` array, or non-`.docx` upload."},
        413: {"model": ErrorResponse, "description": "`result_file` exceeds the 5 MB limit."},
    },
)
async def import_run(
    result_file: UploadFile = File(
        ...,
        description="Saved `final.json` or full Dify `response.json` (`.json`, max 5 MB).",
    ),
    report_document: UploadFile = File(
        None,
        description="Current operational report (`.docx`, optional).",
    ),
    report_proposal: UploadFile = File(
        None,
        description="Signed agreement or proposal (`.docx`, optional).",
    ),
    supporting_doc: UploadFile = File(
        None,
        description="Supporting document (`.docx`, optional).",
    ),
    report_history: List[UploadFile] = File(
        default=[],
        description="Previous operational reports (`.docx`, optional, multiple allowed).",
    ),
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


@app.get(
    "/api/runs/{run_id}",
    tags=["Runs"],
    summary="Get run status and results",
    description=(
        "Return full run metadata, elapsed time, parsed `result.json` / `output_meta.json` / `final.json`, "
        "workflow error summary (`_workflow`, `workflow_status`, `workflow_error`, `has_response`), "
        "stored documents list, and UI status hint."
    ),
    responses={
        200: {"model": RunDetailResponse, "description": "Run status and artifacts."},
        404: {"model": ErrorResponse, "description": "Run not found."},
    },
)
async def get_run(
    run_id: str = PathParam(..., description="Run identifier returned by `POST /api/runs` or `POST /api/runs/import`."),
):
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


@app.get(
    "/api/runs/{run_id}/documents",
    tags=["Documents"],
    summary="List stored documents for a run",
    description="Return the stored document manifest (`report_final`, `supporting_doc`, `proposal`, `history`) for a run.",
    responses={
        200: {"model": DocumentListResponse, "description": "Stored document list."},
        404: {"model": ErrorResponse, "description": "Run not found."},
    },
)
async def list_run_documents(
    run_id: str = PathParam(..., description="Run identifier."),
):
    if not storage.get(run_id):
        raise HTTPException(404, "Run not found.")
    return {"documents": documents.list_documents(_run_dir(run_id))}


@app.get(
    "/api/runs/{run_id}/documents/{role}/original",
    response_class=FileResponse,
    tags=["Documents"],
    summary="Download original uploaded DOCX",
    description="Download the stored original `.docx` file for the specified document role and 1-based index.",
    responses={
        200: {
            "content": {_DOCX_MIME: {"schema": {"type": "string", "format": "binary"}}},
            "description": "Original `.docx` file.",
        },
        404: {"model": ErrorResponse, "description": "Document entry or original file missing."},
    },
)
async def download_original(
    run_id: str = PathParam(..., description="Run identifier."),
    role: str = PathParam(..., description="Document role: `report_final`, `supporting_doc`, `proposal`, or `history`."),
    index: int = Query(1, description="1-based index (used when multiple `history` documents exist)."),
):
    entry = documents.get_document(_run_dir(run_id), role, index)
    if not entry:
        raise HTTPException(404, "Document not found.")
    path = _run_dir(run_id) / entry["original"]
    if not path.exists():
        raise HTTPException(404, "Original document file missing.")
    return FileResponse(str(path), media_type=_DOCX_MIME,
                        filename=entry.get("filename") or path.name)


@app.get(
    "/api/runs/{run_id}/documents/{role}/pdf",
    response_class=FileResponse,
    tags=["Documents"],
    summary="Get converted PDF for a document",
    description="Return the cached LibreOffice-converted PDF for the given document role, converting on demand if needed.",
    responses={
        200: {
            "content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}},
            "description": "Converted PDF document.",
        },
        500: {"model": ErrorResponse, "description": "LibreOffice PDF conversion failed."},
    },
)
async def download_pdf(
    run_id: str = PathParam(..., description="Run identifier."),
    role: str = PathParam(..., description="Document role: `report_final`, `supporting_doc`, `proposal`, or `history`."),
    index: int = Query(1, description="1-based document index."),
):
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


@app.get(
    "/api/runs/{run_id}/documents/{role}/thumbnails/{page}",
    response_class=FileResponse,
    tags=["Documents"],
    summary="Get pre-generated page thumbnail",
    description="Return the pre-generated JPEG thumbnail for a 1-based PDF page number.",
    responses={
        200: {
            "content": {"image/jpeg": {"schema": {"type": "string", "format": "binary"}}},
            "description": "JPEG thumbnail image.",
        },
        404: {"model": ErrorResponse, "description": "Thumbnail not yet generated or page out of range."},
    },
)
async def document_thumbnail(
    run_id: str = PathParam(..., description="Run identifier."),
    role: str = PathParam(..., description="Document role."),
    page: int = PathParam(..., description="1-based PDF page number."),
    index: int = Query(1, description="1-based document index."),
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


@app.get(
    "/api/runs/{run_id}/images",
    tags=["Evidence & Artifacts"],
    summary="Get extracted image evidence manifest",
    description=(
        "Return extracted DOCX evidence photos in source document order with KPI/milestone mappings, "
        "`is_unrelated` flags, and local `/api/runs/{run_id}/images/{source}/{index}` URLs. "
        "Extracts images lazily if `images.json` has not been created yet."
    ),
    responses={
        200: {"model": ImageEvidenceManifest, "description": "Image evidence manifest."},
        404: {"model": ErrorResponse, "description": "Run not found."},
    },
)
async def run_images(
    run_id: str = PathParam(..., description="Run identifier."),
):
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


@app.get(
    "/api/runs/{run_id}/images/{source}/{image_index}",
    response_class=FileResponse,
    tags=["Evidence & Artifacts"],
    summary="Fetch an extracted evidence image",
    description="Serve an image extracted from a source DOCX file by source label (e.g. `support`, `report`) and 1-based index.",
    responses={
        200: {
            "content": {"image/*": {"schema": {"type": "string", "format": "binary"}}},
            "description": "Extracted image binary.",
        },
        404: {"model": ErrorResponse, "description": "Image manifest or image file not found."},
    },
)
async def run_image(
    run_id: str = PathParam(..., description="Run identifier."),
    source: str = PathParam(..., description="Image source key (e.g. `support`, `report`)."),
    image_index: int = PathParam(..., description="1-based image index within the source document."),
):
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


@app.get(
    "/api/runs/{run_id}/record",
    tags=["Evidence & Artifacts"],
    summary="Get run provenance record",
    description="Return `record.json` containing original filenames, file sizes, SHA-256 hashes, and extracted image records.",
    responses={
        200: {"model": RunRecordResponse, "description": "Run provenance record (`record.json`)."},
        404: {"model": ErrorResponse, "description": "Record not yet generated."},
    },
)
async def run_record(
    run_id: str = PathParam(..., description="Run identifier."),
):
    path = _run_dir(run_id) / "record.json"
    if not path.exists():
        raise HTTPException(404, "Record not ready.")
    return FileResponse(str(path), media_type="application/json")


@app.get(
    "/api/runs/{run_id}/documents/{role}/prep",
    tags=["Documents"],
    summary="Get document finding locations and headings",
    description=(
        "Ensure PDF conversion and return cached or freshly computed finding locations (`prep.json`, "
        "`PREP_VERSION=14`), including sentence/cell highlights, exact-value inner boxes, cross-page "
        "matches, per-evidence `evidence_locations[]`, and detected section headings."
    ),
    responses={
        200: {"model": DocumentPrepResponse, "description": "Prepared finding locations and headings."},
        404: {"model": ErrorResponse, "description": "Run not found."},
        500: {"model": ErrorResponse, "description": "Document conversion or location indexing failed."},
    },
)
async def document_prep(
    run_id: str = PathParam(..., description="Run identifier."),
    role: str = PathParam(..., description="Document role: `report_final`, `supporting_doc`, `proposal`, or `history`."),
    index: int = Query(1, description="1-based document index."),
):
    if not storage.get(run_id):
        raise HTTPException(404, "Run not found.")
    try:
        return documents.prepare_document(_run_dir(run_id), role, index)
    except Exception as exc:
        raise HTTPException(500, f"{type(exc).__name__}: {exc}")


@app.post(
    "/api/runs/{run_id}/cancel",
    tags=["Runs"],
    summary="Cancel an active run",
    description="Mark a `pending`, `uploading`, `running`, or `parsing` run as `cancelled`. Returns `ok: false` if the run is already terminal.",
    responses={
        200: {"model": CancelResponse, "description": "Cancel outcome."},
        404: {"model": ErrorResponse, "description": "Run not found."},
    },
)
async def cancel_run(
    run_id: str = PathParam(..., description="Run identifier."),
):
    info = storage.get(run_id)
    if not info:
        raise HTTPException(404, "Run not found.")
    status = info.get("status", "")
    if status in _ACTIVE:
        storage.update(run_id, status="cancelled")
        return {"ok": True}
    return {"ok": False, "reason": f"cannot cancel a {status} run"}


@app.post(
    "/api/runs/{run_id}/requeue",
    tags=["Runs"],
    summary="Requeue a run from stored documents",
    description=(
        "Start a new workflow attempt (`attempt + 1`) reusing the same `request_uuid`, `output_mode`, "
        "and stored original `.docx` files without overwriting the prior run. Imported runs cannot be requeued."
    ),
    responses={
        200: {"model": RunSubmitResponse, "description": "New requeued attempt started."},
        400: {"model": ErrorResponse, "description": "Imported runs cannot be requeued."},
        404: {"model": ErrorResponse, "description": "Run not found."},
        409: {"model": ErrorResponse, "description": "Run or sibling attempt is still active, or stored DOCX files are missing."},
    },
)
async def requeue_run(
    run_id: str = PathParam(..., description="Completed, failed, or cancelled run identifier to requeue."),
):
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


@app.delete(
    "/api/runs/{run_id}",
    tags=["Runs"],
    summary="Delete a run and its stored files",
    description="Remove a non-active run entry from `_runs.json` and recursively delete its run directory.",
    responses={
        200: {"model": DeleteResponse, "description": "Run deleted."},
        404: {"model": ErrorResponse, "description": "Run not found."},
        409: {"model": ErrorResponse, "description": "Cannot delete an active run."},
    },
)
async def delete_run(
    run_id: str = PathParam(..., description="Run identifier."),
):
    info = storage.get(run_id)
    if not info:
        raise HTTPException(404, "Run not found.")
    if info.get("status") in _ACTIVE:
        raise HTTPException(409, "Cannot delete a running run.")
    storage.delete_run(run_id)
    return {"ok": True}


@app.delete(
    "/api/history",
    tags=["History & Health"],
    summary="Delete all stored runs",
    description="Clear the entire run history index and delete all run directories when no run is currently active.",
    responses={
        200: {"model": ClearHistoryResponse, "description": "History cleared."},
        409: {"model": ErrorResponse, "description": "Cannot clear history while a run is active."},
    },
)
async def clear_history():
    active = [e for e in storage.list_runs() if e.get("status") in _ACTIVE]
    if active:
        raise HTTPException(409, "Cannot clear history while a run is active.")
    count = storage.clear()
    return {"ok": True, "deleted": count}


@app.get(
    "/api/history",
    tags=["History & Health"],
    summary="List recent runs",
    description="Return recent run index entries sorted newest first.",
    responses={
        200: {"model": HistoryResponse, "description": "Recent runs list."},
    },
)
async def list_history(
    limit: int = Query(50, description="Maximum number of recent runs to return."),
):
    return {"runs": storage.list_runs(limit=limit)}


@app.get(
    "/api/health",
    tags=["History & Health"],
    summary="Check Dify connectivity and portal environment",
    description="Probe `GET {DIFY_BASE_URL}/info` using `DIFY_API_KEY` and report static asset, runs directory, and LibreOffice status.",
    responses={
        200: {"model": HealthResponse, "description": "Health check payload."},
    },
)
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


@app.get(
    "/api/runs/{run_id}/download",
    response_class=FileResponse,
    tags=["Evidence & Artifacts"],
    summary="Download a run artifact file",
    description="Download a top-level artifact from the run directory (e.g. `output.txt`, `response.json`, `final.json`, `result.json`, `output_meta.json`, `record.json`).",
    responses={
        200: {
            "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
            "description": "Requested run artifact file.",
        },
        404: {"model": ErrorResponse, "description": "Artifact file not found."},
    },
)
async def download_artifact(
    run_id: str = PathParam(..., description="Run identifier."),
    artifact: str = Query(
        "output.txt",
        description="Artifact filename within the run directory (basename only; path traversal is stripped).",
        examples=["output.txt", "response.json", "final.json", "result.json"],
    ),
):
    safe_name = Path(artifact).name
    p = _run_dir(run_id) / safe_name
    if not p.exists():
        raise HTTPException(404, f"Artifact '{safe_name}' not found.")
    return FileResponse(str(p), filename=safe_name)


@app.get(
    "/api/runs/{run_id}/export",
    response_class=FileResponse,
    tags=["Evidence & Artifacts"],
    summary="Export standalone HTML or annotated PDF audit report",
    description=(
        "Build (or reuse the cached) audit report export for a completed run, including "
        "the Assessment Summary, Current Report pages, and appended Supporting Document "
        "pages (when present) with highlighted findings. "
        "`format=html` returns a self-contained offline HTML report; `format=pdf` returns a "
        "vector annotated PDF report. Returns `409` while the run is active, when no "
        "`final.json` is available, or when the export cannot be generated."
    ),
    responses={
        200: {
            "content": {
                "text/html": {"schema": {"type": "string"}},
                "application/pdf": {"schema": {"type": "string", "format": "binary"}},
            },
            "description": "Standalone offline HTML report or vector annotated PDF report.",
        },
        400: {"model": ErrorResponse, "description": "Unsupported `format` query value (must be `html` or `pdf`)."},
        404: {"model": ErrorResponse, "description": "Run not found."},
        409: {"model": ErrorResponse, "description": "Run is still active, no `final.json` is available, or export generation failed."},
    },
)
async def export_run(
    run_id: str = PathParam(..., description="Run identifier."),
    format: str = Query("pdf", description="Report export format: `html` or `pdf`.", examples=["html", "pdf"]),
):
    fmt = (format or "").strip().lower()
    if fmt not in {"html", "pdf"}:
        raise HTTPException(400, "format must be 'html' or 'pdf'.")
    info = storage.get(run_id)
    if not info:
        raise HTTPException(404, "Run not found.")
    if info.get("status") in _ACTIVE:
        raise HTTPException(409, "Cannot export report while the run is still in progress.")
    if not (_run_dir(run_id) / "final.json").is_file():
        raise HTTPException(409, "No parsed audit result (final.json) is available for this run.")
    try:
        path, media_type, filename = report_export.get_or_build_export(_run_dir(run_id), info, fmt)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return FileResponse(
        str(path),
        media_type=media_type,
        filename=filename,
        headers={"Cache-Control": "no-store"},
    )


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
