"""Document storage, LibreOffice conversion and finding location indexing."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pymupdf

from ui.config import SOFFICE_PATH

SOFFICE = Path(SOFFICE_PATH)
DOC_ROLES = ("report_final", "supporting_doc", "proposal", "history")

_FILE_ALIASES = {
    "report_final": "report_final",
    "report": "report_final",
    "current_report": "report_final",
    "supporting_doc": "supporting_doc",
    "supporting": "supporting_doc",
    "proposal": "proposal",
    "report_proposal": "proposal",
    "history": "history",
    "report_history": "history",
    "previous_report": "history",
}

_SECTION_FALLBACKS = {
    "part_a": ["part a", "basic information"],
    "part_b": ["part b", "project progress"],
    "part_c": ["part c", "comment"],
    "events": ["supporting event records", "event records", "events"],
    "links": ["website / social media links", "website", "social media", "links"],
    "images": ["photos", "images", "supporting document"],
    "kpi": ["kpi", "key performance"],
    "milestones": ["milestone"],
}

_convert_lock = threading.Lock()

PREP_VERSION = 5
_VALUE_RE = re.compile(
    r"https?://\S+"
    r"|\d+(?:\.\d+)?%"
    r"|\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b"
    r"|\b\d+\s*(?:month|months|year|years)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Manifest / storage
# ---------------------------------------------------------------------------

def _manifest_path(run_dir: Path) -> Path:
    return run_dir / "documents.json"


def load_manifest(run_dir: Path) -> Dict[str, Any]:
    p = _manifest_path(run_dir)
    if not p.exists():
        return {"documents": {}}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"documents": {}}


def save_manifest(run_dir: Path, manifest: Dict[str, Any]) -> None:
    _manifest_path(run_dir).write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def safe_filename(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(name)).strip().rstrip(".")
    return cleaned or "document.docx"


def role_dir(run_dir: Path, role: str) -> Path:
    if role not in DOC_ROLES:
        raise ValueError(f"unknown document role: {role}")
    return run_dir / "documents" / role


def save_upload(run_dir: Path, role: str, filename: str, data: bytes) -> Dict[str, Any]:
    d = role_dir(run_dir, role)
    d.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(run_dir)
    docs = manifest.setdefault("documents", {})

    if role == "history":
        items = docs.get("history")
        if not isinstance(items, list):
            items = []
        index = len(items) + 1
        docx = d / f"{index:03d}.docx"
        entry = {
            "role": role,
            "index": index,
            "filename": filename,
            "original": str(docx.relative_to(run_dir)).replace("\\", "/"),
            "size": len(data),
            "pdf": None,
            "pages": 0,
            "status": "saved",
        }
        docx.write_bytes(data)
        items.append(entry)
        docs["history"] = items
        save_manifest(run_dir, manifest)
        return entry

    docx = d / "original.docx"
    docx.write_bytes(data)
    entry = {
        "role": role,
        "index": 1,
        "filename": filename,
        "original": str(docx.relative_to(run_dir)).replace("\\", "/"),
        "size": len(data),
        "pdf": None,
        "pages": 0,
        "status": "saved",
    }
    docs[role] = entry
    save_manifest(run_dir, manifest)
    return entry


def update_entry(run_dir: Path, role: str, index: int, **fields: Any) -> Dict[str, Any]:
    manifest = load_manifest(run_dir)
    docs = manifest.setdefault("documents", {})
    if role == "history":
        items = docs.get("history") or []
        for item in items:
            if int(item.get("index") or 1) == index:
                item.update(fields)
                break
        docs["history"] = items
        entry = next((i for i in items if int(i.get("index") or 1) == index), {})
    else:
        entry = docs.get(role) or {}
        entry.update(fields)
        docs[role] = entry
    save_manifest(run_dir, manifest)
    return entry


def list_documents(run_dir: Path) -> List[Dict[str, Any]]:
    docs = load_manifest(run_dir).get("documents") or {}
    out: List[Dict[str, Any]] = []
    for role in ("report_final", "supporting_doc", "proposal", "history"):
        value = docs.get(role)
        if isinstance(value, list):
            out.extend(value)
        elif isinstance(value, dict) and value:
            out.append(value)
    return out


def get_document(run_dir: Path, role: str, index: int = 1) -> Optional[Dict[str, Any]]:
    for entry in list_documents(run_dir):
        if entry.get("role") == role and int(entry.get("index") or 1) == index:
            return entry
    return None


def evidence_role(file_name: str) -> str:
    key = str(file_name or "").strip().lower()
    if key in _FILE_ALIASES:
        return _FILE_ALIASES[key]
    for prefix, role in _FILE_ALIASES.items():
        if key.startswith(prefix):
            return role
    return key


# ---------------------------------------------------------------------------
# LibreOffice conversion
# ---------------------------------------------------------------------------

def _run_soffice(docx: Path, outdir: Path, profile: Path) -> subprocess.CompletedProcess:
    cmd = [
        str(SOFFICE),
        "--headless",
        "--norestore",
        "--invisible",
        "--nodefault",
        "--nolockcheck",
        "--nofirststartwizard",
        f"-env:UserInstallation=file:///{profile.as_posix()}",
        "--convert-to",
        "pdf:writer_pdf_Export",
        "--outdir",
        str(outdir),
        str(docx),
    ]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=180)


def ensure_pdf(run_dir: Path, role: str, index: int = 1) -> Dict[str, Any]:
    entry = get_document(run_dir, role, index)
    if not entry:
        raise FileNotFoundError(f"document not found: {role}#{index}")

    d = role_dir(run_dir, role)
    pdf = d / (f"{index:03d}.pdf" if role == "history" else "document.pdf")
    docx = run_dir / entry["original"]

    if pdf.exists() and entry.get("status") == "ready":
        return entry
    if not SOFFICE.exists():
        raise RuntimeError(f"LibreOffice not found at {SOFFICE}")
    if not docx.exists():
        raise FileNotFoundError(f"original document missing: {docx}")

    with _convert_lock:
        if pdf.exists() and entry.get("status") == "ready":
            return entry

        profile = Path(tempfile.gettempdir()) / f"lo_{uuid.uuid4().hex}"
        outdir = profile / "out"
        outdir.mkdir(parents=True, exist_ok=True)
        try:
            result = _run_soffice(docx, outdir, profile)
            produced = outdir / (docx.stem + ".pdf")
            if not produced.exists():
                tail = (result.stderr or result.stdout or "")[-800:]
                raise RuntimeError(f"LibreOffice conversion failed: {tail}")
            shutil.move(str(produced), str(pdf))
            with pymupdf.open(str(pdf)) as pdf_doc:
                pages = pdf_doc.page_count
            return update_entry(
                run_dir,
                role,
                index,
                pdf=str(pdf.relative_to(run_dir)).replace("\\", "/"),
                pages=pages,
                status="ready",
            )
        finally:
            shutil.rmtree(profile, ignore_errors=True)


# ---------------------------------------------------------------------------
# Text extraction / matching
# ---------------------------------------------------------------------------

def _norm(text: str) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip().casefold()
    return text.strip(" .:;·—-–")


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", _norm(text))


def _page_lines(page: pymupdf.Page) -> List[Dict[str, Any]]:
    lines: List[Dict[str, Any]] = []
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = line.get("spans") or []
            if not spans:
                continue
            text = " ".join((s.get("text") or "").strip() for s in spans).strip()
            if not text:
                continue
            lines.append(
                {
                    "text": text,
                    "norm": _norm(text),
                    "compact": _compact(text),
                    "bbox": [float(v) for v in line.get("bbox", [0, 0, 0, 0])],
                    "dir": line.get("dir", (1, 0)),
                    "size": max(float(s.get("size") or 0) for s in spans),
                    "bold": any(
                        "bold" in str(s.get("font") or "").lower()
                        or (int(s.get("flags") or 0) & 16)
                        for s in spans
                    ),
                }
            )
    return lines


def _subject_name(subject: Any) -> Optional[str]:
    """Extract the event/record name from a subject like ``event:('name', '', '')``."""
    if not subject:
        return None
    text = str(subject).strip()
    match = re.search(r"\(\s*['\"]([^'\"]+)['\"]", text)
    if match:
        return match.group(1).strip()
    if ":" in text:
        text = text.split(":", 1)[1].strip()
    return text.strip("()'\" ") or None


def _find_term(
    pages: List[List[Dict[str, Any]]],
    page_sizes: Dict[int, Tuple[float, float]],
    term: str,
    matched_by: str,
) -> Optional[Dict[str, Any]]:
    target = _norm(term)
    target_c = _compact(term)
    if not target_c:
        return None

    candidates: List[Dict[str, Any]] = []
    for page_index, lines in enumerate(pages, 1):
        page_w, page_h = page_sizes.get(page_index, (595.0, 842.0))
        for line in lines:
            text_norm = line["norm"]
            text_c = line["compact"]
            score = 0
            if text_norm == target or text_c == target_c:
                score = 100
            elif target and target in text_norm:
                score = 85
            elif target_c in text_c:
                score = 80
            elif target and text_norm in target and len(text_norm) >= len(target) * 0.75:
                score = 60
            else:
                words = [w for w in re.split(r"[^0-9a-zA-Z\u4e00-\u9fff]+", target) if len(w) > 1]
                if words:
                    hits = sum(1 for w in words if w in text_norm)
                    if hits >= max(2, len(words) - 1):
                        score = 40 + hits
            if not score:
                continue

            x0, y0, x1, y1 = line["bbox"]
            width_ratio = (x1 - x0) / max(page_w, 1.0)
            total = score
            if line["bold"]:
                total += 10
            if line["size"] >= 11:
                total += 5
            if width_ratio >= 0.15:
                total += 15
            if width_ratio < 0.05:
                total -= 40
            if abs(float(line["dir"][1])) > 0.1:
                total -= 100  # rotated labels / marginal text
            if re.search(r"\.{3,}\s*\d+$", line["text"]):
                total -= 50  # table of contents

            candidates.append(
                {
                    "page": page_index,
                    "bbox": [x0, y0, x1, y1],
                    "text": line["text"],
                    "total": total,
                    "matched_by": matched_by,
                }
            )

    if not candidates:
        return None
    candidates.sort(key=lambda c: (c["total"], -c["page"]), reverse=True)
    best = candidates[0]
    page_w, page_h = page_sizes.get(best["page"], (595.0, 842.0))
    x0, y0, x1, y1 = best["bbox"]
    rect = [
        max(0.0, min(1.0, x0 / page_w)),
        max(0.0, min(1.0, y0 / page_h)),
        max(0.0, min(1.0, x1 / page_w)),
        max(0.0, min(1.0, y1 / page_h)),
    ]
    return {
        "status": "found",
        "page": best["page"],
        "rects": [rect],
        "text": best["text"],
        "matched_by": best["matched_by"],
        "score": best["total"],
    }


def _section_terms(finding: Dict[str, Any], ev: Dict[str, Any]) -> List[Tuple[str, str]]:
    terms: List[Tuple[str, str]] = []
    subject = _subject_name(finding.get("subject"))
    if subject:
        terms.append((subject, "subject"))

    # Values in found / expected / message locate the actual evidence line
    # better than a section label (the workflow often supplies a broad section).
    for field in ("found", "expected", "message"):
        text = str(finding.get(field) or "")
        for match in _VALUE_RE.findall(text):
            value = match.strip(" .,;:()[]{}")
            if len(value) >= 2:
                terms.append((value, "value"))

    section = str(ev.get("section") or "").strip()
    if section:
        terms.append((section, "section"))
    key = str(ev.get("section_key") or "").lower()
    for keyword in _SECTION_FALLBACKS.get(key, []):
        terms.append((keyword, "fallback"))
    return list(dict.fromkeys(terms))


def _event_like_page(pages: List[List[Dict[str, Any]]]) -> Optional[int]:
    """First page that looks like an event record (date / time / venue)."""
    for page_index, lines in enumerate(pages, 1):
        text = " ".join(line["text"] for line in lines)
        if re.search(
            r"(日期|時間|地點|\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\bQ[1-4]\b)",
            text,
        ):
            return page_index
    return None


def _locate_finding(
    pages: List[List[Dict[str, Any]]],
    page_sizes: Dict[int, Tuple[float, float]],
    image_pages: List[int],
    finding: Dict[str, Any],
    evidence: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    best: Optional[Dict[str, Any]] = None
    for ev in evidence:
        for term, matched_by in _section_terms(finding, ev):
            found = _find_term(pages, page_sizes, term, matched_by)
            if found and (best is None or found.get("score", 0) > best.get("score", 0)):
                best = found
    if best:
        best.pop("score", None)
        return best

    keys = {str(ev.get("section_key") or "").lower() for ev in evidence}

    # Event records without a usable event name: point at the first event page.
    if keys & {"events", "event_records", "support_records"}:
        page = _event_like_page(pages)
        if page:
            return {
                "status": "approximate",
                "page": page,
                "rects": [],
                "text": "",
                "matched_by": "event_page",
            }

    # Image-based evidence: point at the first page that contains images.
    if keys & {"images", "photos"} and image_pages:
        return {
            "status": "found",
            "page": image_pages[0],
            "rects": [],
            "text": "",
            "matched_by": "images",
        }

    return {
        "status": "not_found",
        "page": None,
        "rects": [],
        "text": "",
        "matched_by": None,
    }


def _headings(pages: List[List[Dict[str, Any]]], max_items: int = 80) -> List[Dict[str, Any]]:
    sizes = [line["size"] for lines in pages for line in lines]
    if not sizes:
        return []
    sizes.sort()
    median = sizes[len(sizes) // 2] or 10.0

    out: List[Dict[str, Any]] = []
    for page_index, lines in enumerate(pages, 1):
        for line in lines:
            text = line["text"].strip()
            if not (3 <= len(text) <= 120):
                continue
            if not (line["bold"] or line["size"] >= median * 1.15):
                continue
            if re.fullmatch(r"[\d\W_]+", text):
                continue
            out.append(
                {
                    "text": text,
                    "page": page_index,
                    "size": round(line["size"], 1),
                    "bold": line["bold"],
                }
            )
            if len(out) >= max_items:
                return out
    return out


# ---------------------------------------------------------------------------
# Preparation: conversion + per-finding locations
# ---------------------------------------------------------------------------

def _prep_path(run_dir: Path, role: str, index: int) -> Path:
    d = role_dir(run_dir, role)
    return d / (f"{index:03d}.prep.json" if role == "history" else "prep.json")


def prepare_document(run_dir: Path, role: str, index: int = 1) -> Dict[str, Any]:
    """Convert + compute finding locations and headings; cached in prep.json."""
    entry = ensure_pdf(run_dir, role, index)
    prep_path = _prep_path(run_dir, role, index)
    final_path = run_dir / "final.json"

    if prep_path.exists():
        try:
            cached = json.loads(prep_path.read_text(encoding="utf-8"))
            if (
                cached.get("version") == PREP_VERSION
                and (not final_path.exists() or prep_path.stat().st_mtime >= final_path.stat().st_mtime)
            ):
                return cached
        except Exception:
            pass

    final: Dict[str, Any] = {}
    if final_path.exists():
        try:
            final = json.loads(final_path.read_text(encoding="utf-8"))
        except Exception:
            final = {}

    pdf_path = run_dir / entry["pdf"]
    with pymupdf.open(str(pdf_path)) as doc:
        page_sizes: Dict[int, Tuple[float, float]] = {}
        pages: List[List[Dict[str, Any]]] = []
        image_pages: List[int] = []
        for page_number, page in enumerate(doc, 1):
            rect = page.rect
            page_sizes[page_number] = (float(rect.width), float(rect.height))
            pages.append(_page_lines(page))
            if page.get_images(full=True):
                image_pages.append(page_number)

    locations: List[Dict[str, Any]] = []
    for finding_index, finding in enumerate(final.get("findings") or []):
        evidence = [
            ev
            for ev in (finding.get("evidence") or [])
            if evidence_role(ev.get("file")) == role
        ]
        if not evidence:
            continue
        location = _locate_finding(pages, page_sizes, image_pages, finding, evidence)
        locations.append(
            {
                "finding_index": finding_index,
                "check": finding.get("check"),
                "severity": finding.get("severity"),
                **location,
            }
        )

    payload = {
        "role": role,
        "index": index,
        "version": PREP_VERSION,
        "status": entry.get("status"),
        "pages": entry.get("pages") or len(pages),
        "findings": locations,
        "headings": _headings(pages),
    }
    prep_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return payload


def prepare_all(run_dir: Path) -> Dict[str, Any]:
    """Prepare every stored document that has findings; returns role → prep."""
    out: Dict[str, Any] = {}
    for entry in list_documents(run_dir):
        role = entry.get("role")
        index = int(entry.get("index") or 1)
        try:
            out[f"{role}:{index}"] = prepare_document(run_dir, role, index)
        except Exception as exc:
            out[f"{role}:{index}"] = {
                "role": role,
                "index": index,
                "status": "conversion_failed",
                "error": f"{type(exc).__name__}: {exc}",
            }
    return out


# ---------------------------------------------------------------------------
# Images, thumbnails, record, warm-up
# ---------------------------------------------------------------------------

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_SOURCE_ORDER = {"report": 0, "support": 1, "history": 2}


def _natural_key(name: str):
    return [
        int(part) if part.isdigit() else part.lower()
        for part in re.split(r"(\d+)", str(name))
    ]


def _docx_media(docx: Path) -> List[Tuple[str, bytes]]:
    if not docx.exists():
        return []
    with zipfile.ZipFile(docx) as archive:
        names = [
            name for name in archive.namelist()
            if name.startswith("word/media/") and not name.endswith("/")
        ]
        names.sort(key=lambda name: _natural_key(Path(name).stem))
        return [(Path(name).name, archive.read(name)) for name in names]


def _image_document(run_dir: Path, photo: Dict[str, Any]) -> Tuple[Optional[str], int]:
    source = str(photo.get("source") or "").lower()
    if source == "report":
        return "report_final", 1
    if source == "support":
        return "supporting_doc", 1
    if source == "history":
        wanted = str(photo.get("source_file_name") or "")
        for entry in list_documents(run_dir):
            if entry.get("role") == "history" and (
                not wanted or entry.get("filename") == wanted
            ):
                return "history", int(entry.get("index") or 1)
        return "history", 1
    return None, 1


def extract_images(run_dir: Path, final: Dict[str, Any]) -> Dict[str, Any]:
    """Extract evidence photos from the source DOCX in document order."""
    image_compare = (
        final.get("image_compare")
        or (final.get("data") or {}).get("image_compare")
        or {}
    )
    photos = [
        photo for photo in ((image_compare.get("photos") or {}).get("photos") or [])
        if isinstance(photo, dict)
    ]
    photos.sort(key=lambda p: (
        _SOURCE_ORDER.get(str(p.get("source") or ""), 9),
        int(p.get("source_index") or p.get("index") or 0),
    ))

    images_dir = run_dir / "images"
    out: List[Dict[str, Any]] = []
    media_cache: Dict[str, List[Tuple[str, bytes]]] = {}

    for photo in photos:
        source = str(photo.get("source") or "support").lower()
        index = int(photo.get("source_index") or photo.get("index") or 0)
        role, doc_index = _image_document(run_dir, photo)
        status = "missing"
        local_path = None

        if role:
            entry = get_document(run_dir, role, doc_index)
            if entry:
                original = run_dir / entry["original"]
                cache_key = f"{role}:{doc_index}"
                if cache_key not in media_cache:
                    media_cache[cache_key] = _docx_media(original)
                media = media_cache[cache_key]
                if 1 <= index <= len(media):
                    filename, data = media[index - 1]
                    ext = Path(filename).suffix.lower()
                    if ext in _IMAGE_EXTS:
                        target_dir = images_dir / source
                        target_dir.mkdir(parents=True, exist_ok=True)
                        target = target_dir / f"{index:03d}{ext}"
                        target.write_bytes(data)
                        local_path = str(target.relative_to(run_dir)).replace("\\", "/")
                        status = "ok"
                    else:
                        status = "unsupported"

        is_unrelated = bool(photo.get("unrelated")) or (
            photo.get("kpi_no") is None and photo.get("milestone_no") is None
        )
        out.append({
            **photo,
            "is_unrelated": is_unrelated,
            "extract_status": status,
            "local_path": local_path,
        })

    support_images = image_compare.get("support_images") or {}
    payload = {
        "photos": out,
        "excluded": support_images.get("excluded") or [],
        "unmapped": support_images.get("unmapped") or [],
        "source_summary": image_compare.get("source_summary") or {},
    }
    (run_dir / "images.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return payload


def generate_thumbnails(run_dir: Path, role: str, index: int = 1, width: int = 120) -> List[Path]:
    entry = ensure_pdf(run_dir, role, index)
    pdf_path = run_dir / entry["pdf"]
    thumb_dir = run_dir / "thumbnails" / f"{role}_{index:03d}"
    thumb_dir.mkdir(parents=True, exist_ok=True)
    for old in thumb_dir.glob("*.jpg"):
        old.unlink(missing_ok=True)

    made: List[Path] = []
    with pymupdf.open(str(pdf_path)) as doc:
        for page_number, page in enumerate(doc, 1):
            zoom = max(0.05, width / max(float(page.rect.width), 1.0))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            target = thumb_dir / f"{page_number:03d}.jpg"
            pix.save(str(target))
            made.append(target)
    return made


def write_record(
    storage: Any,
    run_id: str,
    source: str = "workflow",
    result_source: Optional[str] = None,
) -> Dict[str, Any]:
    run_dir = storage.base / run_id
    entry = storage.get(run_id)
    documents = list_documents(run_dir)
    originals = []
    for doc in documents:
        path = run_dir / doc["original"]
        digest = ""
        if path.exists():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        originals.append({
            "role": doc.get("role"),
            "index": doc.get("index") or 1,
            "filename": doc.get("filename"),
            "size": doc.get("size"),
            "sha256": digest,
            "path": doc.get("original"),
            "pages": doc.get("pages"),
        })

    images_path = run_dir / "images.json"
    images = json.loads(images_path.read_text(encoding="utf-8")) if images_path.exists() else {"photos": []}

    record = {
        "run_id": run_id,
        "source": source,
        "result_source": result_source,
        "created_at": entry.get("created_at"),
        "status": entry.get("status"),
        "originals": originals,
        "images": images.get("photos") or [],
        "excluded_images": images.get("excluded") or [],
    }
    (run_dir / "record.json").write_text(
        json.dumps(record, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return record


def warm_run(
    storage: Any,
    run_id: str,
    source: str = "workflow",
    result_source: Optional[str] = None,
) -> None:
    """Pre-convert PDFs, compute locations, generate thumbnails and images."""
    run_dir = storage.base / run_id
    if not run_dir.exists() or not storage.get(run_id):
        return
    storage.update(run_id, documents_ready="warming", warm_error=None)
    errors: List[str] = []
    try:
        for doc in list_documents(run_dir):
            if not run_dir.exists() or not storage.get(run_id):
                return
            if doc.get("role") == "proposal":
                continue
            role = doc.get("role")
            index = int(doc.get("index") or 1)
            try:
                prepare_document(run_dir, role, index)
                generate_thumbnails(run_dir, role, index)
            except Exception as exc:
                errors.append(f"{role}#{index}: {type(exc).__name__}: {exc}")

        if not run_dir.exists() or not storage.get(run_id):
            return
        final: Dict[str, Any] = {}
        final_path = run_dir / "final.json"
        if final_path.exists():
            try:
                final = json.loads(final_path.read_text(encoding="utf-8"))
            except Exception:
                final = {}
        extract_images(run_dir, final)
        write_record(storage, run_id, source, result_source)
        if not run_dir.exists() or not storage.get(run_id):
            return
        storage.update(
            run_id,
            documents_ready="ready" if not errors else "partial",
            warm_error="; ".join(errors)[:1000] if errors else None,
        )
    except Exception as exc:
        if run_dir.exists() and storage.get(run_id):
            storage.update(
                run_id,
                documents_ready="failed",
                warm_error=f"{type(exc).__name__}: {exc}",
            )
