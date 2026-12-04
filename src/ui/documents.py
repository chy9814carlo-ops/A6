"""Document storage, LibreOffice conversion and finding location indexing."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import threading
import unicodedata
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

PREP_VERSION = 9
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
    text = unicodedata.normalize("NFKC", str(text or ""))
    text = re.sub(r"\s+", " ", text).strip().casefold()
    return text.strip(" .:;·—-–")


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", _norm(text))


def _page_lines(page: pymupdf.Page) -> List[Dict[str, Any]]:
    lines: List[Dict[str, Any]] = []
    for block_index, block in enumerate(page.get_text("dict").get("blocks", [])):
        if block.get("type") != 0:
            continue
        for line_index, line in enumerate(block.get("lines", [])):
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
                    "block": block_index,
                    "line": line_index,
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


_SENTENCE_END_RE = re.compile(r"[.!?。！？；;]\s*$")
_CLOSING_BOUNDARY_RE = re.compile(r"[)）:：]\s*$")
_LINE_BREAK_HYPHEN_RE = re.compile(r"[-\u2010\u2011\u2012\u2013]\s*$")
_BULLET_START_RE = re.compile(
    r"^\s*(?:[•●○◦▪▫‣⁃*]|[\uf06c\uf0b7\uf0a7]|[-–—]\s|\(?\d+[.)]\s)"
)


def _same_text_flow(previous: Dict[str, Any], line: Dict[str, Any]) -> bool:
    """Conservative check that two PDF lines belong to the same cell/paragraph."""
    px0, py0, px1, py1 = previous["bbox"]
    x0, y0, x1, y1 = line["bbox"]
    prev_h = max(1.0, py1 - py0)
    line_h = max(1.0, y1 - y0)
    gap = y0 - py1
    if gap > max(8.0, 1.8 * max(prev_h, line_h)):
        return False
    overlap = max(0.0, min(px1, x1) - max(px0, x0))
    min_width = max(1.0, min(px1 - px0, x1 - x0))
    if overlap >= 0.15 * min_width:
        return True
    return abs(x0 - px0) <= 0.25 * max(px1 - px0, x1 - x0)


_INTERNAL_BULLET_RE = re.compile(r"\s*(?=[•●○◦▪▫‣⁃])")


def _split_bullet_line(line: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Some extractors put several bullet records on one PDF line."""
    text = str(line.get("text") or "")
    parts = [
        part.strip()
        for part in _INTERNAL_BULLET_RE.split(text)
        if part and part.strip()
    ]
    if len(parts) <= 1:
        return [line]
    rows = []
    for part in parts:
        copy = dict(line)
        copy["text"] = part
        copy["norm"] = _norm(part)
        copy["compact"] = _compact(part)
        rows.append(copy)
    return rows


def _sentence_from_lines(page_index: int, lines: List[Dict[str, Any]]) -> Dict[str, Any]:
    texts: List[str] = []
    for index, line in enumerate(lines):
        text = str(line.get("text") or "").strip()
        if index < len(lines) - 1 and _LINE_BREAK_HYPHEN_RE.search(text):
            text = _LINE_BREAK_HYPHEN_RE.sub("", text)
        if text:
            texts.append(text)
    text = re.sub(r"\s+", " ", " ".join(texts)).strip()
    bbox = [
        min(float(line["bbox"][0]) for line in lines),
        min(float(line["bbox"][1]) for line in lines),
        max(float(line["bbox"][2]) for line in lines),
        max(float(line["bbox"][3]) for line in lines),
    ]
    return {
        "page": page_index,
        "lines": lines,
        "text": text,
        "norm": _norm(text),
        "compact": _compact(text),
        "bbox": bbox,
        "blocks": {line.get("block") for line in lines},
    }


def _page_sentences(pages: List[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Group PDF lines into sentence-like units, keeping line bboxes for highlights."""
    sentences: List[Dict[str, Any]] = []
    for page_index, lines in enumerate(pages, 1):
        expanded: List[Dict[str, Any]] = []
        for line in lines:
            expanded.extend(_split_bullet_line(line))
        ordered = sorted(
            expanded,
            key=lambda item: (
                round(float(item["bbox"][1]), 1),
                float(item["bbox"][0]),
            ),
        )
        current: List[Dict[str, Any]] = []
        for line in ordered:
            if current:
                previous = current[-1]
                if (
                    not _same_text_flow(previous, line)
                    or _SENTENCE_END_RE.search(str(previous.get("text") or ""))
                    or _CLOSING_BOUNDARY_RE.search(str(previous.get("text") or ""))
                    or abs(float(previous.get("size") or 0) - float(line.get("size") or 0)) > 2.0
                    or _BULLET_START_RE.match(str(line.get("text") or ""))
                ):
                    sentences.append(_sentence_from_lines(page_index, current))
                    current = []
            current.append(line)
        if current:
            sentences.append(_sentence_from_lines(page_index, current))
    return sentences


def _location_terms(finding: Dict[str, Any], evidence: Dict[str, Any]) -> List[Tuple[str, str, int]]:
    """Build search terms from the finding itself; no rule-id or value-format table."""
    role = evidence_role(evidence.get("file"))
    terms: List[Tuple[str, str, int]] = []
    seen = set()
    assessment = finding.get("assessment") if isinstance(finding.get("assessment"), dict) else {}

    def add(term: Any, matched_by: str, priority: int, allow_bare: bool = False) -> None:
        text = re.sub(r"\s+", " ", str(term or "")).strip()
        if not text:
            return
        if len(text) > 400:
            text = text[:400]
        if re.fullmatch(r"\d{1,3}", text) and not allow_bare:
            return
        key = _norm(text)
        if not key or key in seen:
            return
        seen.add(key)
        terms.append((text, matched_by, priority))

    # Future workflow enrichment: exact per-evidence quote/value/text.
    for field in ("quote", "text", "value"):
        add(evidence.get(field), "evidence_" + field, 100)

    if role == "report_final":
        add(assessment.get("report_text"), "assessment_text", 98)
        add(assessment.get("report_quote"), "assessment_quote", 98)
        add(finding.get("quote"), "quote", 95)
        add(finding.get("expected"), "expected", 85)
        add(assessment.get("report_value"), "assessment_value", 45, allow_bare=True)
    elif role == "supporting_doc":
        add(assessment.get("support_text"), "assessment_text", 98)
        add(assessment.get("support_quote"), "assessment_quote", 98)
        add(finding.get("comparison_quote"), "comparison_quote", 95)
        add(finding.get("found"), "found", 85)
        add(assessment.get("support_value"), "assessment_value", 45, allow_bare=True)
    else:
        add(finding.get("quote"), "quote", 95)
        add(finding.get("comparison_quote"), "comparison_quote", 95)
        add(finding.get("expected"), "expected", 80)
        add(finding.get("found"), "found", 80)

    add(finding.get("exact_quote"), "exact_quote", 95)

    for field in ("expected", "found", "message", "quote", "comparison_quote"):
        for match in _VALUE_RE.findall(str(finding.get(field) or "")):
            add(match, "value", 55)

    add(_subject_name(finding.get("subject")), "subject", 40)
    add(evidence.get("section"), "section", 20)
    key = str(evidence.get("section_key") or "").lower()
    for keyword in _SECTION_FALLBACKS.get(key, []):
        add(keyword, "fallback", 10)
    return terms


def _find_sentence(
    sentences: List[Dict[str, Any]],
    page_sizes: Dict[int, Tuple[float, float]],
    term: str,
    matched_by: str,
    priority: int,
) -> Optional[Dict[str, Any]]:
    target = _norm(term)
    target_compact = _compact(term)
    if not target_compact:
        return None
    target_tokens = [
        token
        for token in re.split(r"[^0-9a-zA-Z\u4e00-\u9fff]+", target)
        if token
    ]
    best: Optional[Dict[str, Any]] = None
    for sentence in sentences:
        score = 0.0
        match_status = ""
        if target and target in sentence["norm"]:
            score, match_status = 100.0, "exact"
        elif target_compact in sentence["compact"]:
            score, match_status = 95.0, "compact"
        elif target_tokens:
            sent_tokens = [
                token
                for token in re.split(
                    r"[^0-9a-zA-Z\u4e00-\u9fff]+", sentence["norm"]
                )
                if token
            ]
            position = -1
            ordered = True
            for token in target_tokens:
                try:
                    position = sent_tokens.index(token, position + 1)
                except ValueError:
                    ordered = False
                    break
            if ordered:
                score = 60.0 + min(20.0, len(target_tokens) * 4.0)
                match_status = "token"
            elif len(target) >= 4:
                from difflib import SequenceMatcher

                ratio = SequenceMatcher(None, target, sentence["norm"]).ratio()
                if ratio >= 0.82:
                    score = 40.0 + ratio * 20.0
                    match_status = "fuzzy"
        if not score:
            continue
        if best is None or score > best["score"]:
            best = {
                "sentence": sentence,
                "score": score,
                "match_status": match_status,
            }
    if not best:
        return None
    sentence = best["sentence"]
    page_w, page_h = page_sizes.get(sentence["page"], (595.0, 842.0))
    rects = []
    for line in sentence["lines"]:
        x0, y0, x1, y1 = line["bbox"]
        rects.append(
            [
                max(0.0, min(1.0, x0 / page_w)),
                max(0.0, min(1.0, y0 / page_h)),
                max(0.0, min(1.0, x1 / page_w)),
                max(0.0, min(1.0, y1 / page_h)),
            ]
        )
    return {
        "status": "found",
        "page": sentence["page"],
        "rects": rects,
        "text": sentence["text"],
        "matched_text": sentence["text"],
        "matched_by": matched_by,
        "match_status": best["match_status"],
        "highlight_mode": "sentence",
        "term": term,
        "priority": priority,
        "score": best["score"],
        "bbox": sentence["bbox"],
        "lines": sentence["lines"],
        "multi_line": len(sentence["lines"]) > 1,
    }


def _find_token_across_lines(
    pages: List[List[Dict[str, Any]]],
    page_sizes: Dict[int, Tuple[float, float]],
    term: str,
    matched_by: str,
    priority: int,
) -> Optional[Dict[str, Any]]:
    """Fallback for terms split across lines, table cells or pages."""
    target_tokens = [
        _norm(token)
        for token in re.split(r"[^0-9a-zA-Z\u4e00-\u9fff]+", str(term or ""))
        if token
    ]
    if len(target_tokens) < 2:
        return None
    occurrences: List[Tuple[int, Dict[str, Any], str]] = []
    for page_index, lines in enumerate(pages, 1):
        for line in lines:
            for token in re.findall(
                r"[0-9a-zA-Z\u4e00-\u9fff]+", str(line.get("text") or "")
            ):
                occurrences.append((page_index, line, _norm(token)))
    best: Optional[Dict[str, Any]] = None
    for start, occurrence in enumerate(occurrences):
        if occurrence[2] != target_tokens[0]:
            continue
        position = start
        matched = [occurrence]
        ok = True
        for target in target_tokens[1:]:
            found = None
            for index in range(position + 1, min(len(occurrences), position + 40)):
                if occurrences[index][2] == target:
                    found = index
                    break
            if found is None:
                ok = False
                break
            matched.append(occurrences[found])
            position = found
        if not ok:
            continue
        pages_hit = {item[0] for item in matched}
        blocks_hit = {(item[0], item[1].get("block")) for item in matched}
        score = 50.0 + min(20.0, len(target_tokens) * 3.0)
        score -= 5.0 * (len(pages_hit) - 1)
        if best is None or score > best["score"]:
            best = {
                "score": score,
                "matched": matched,
                "pages": pages_hit,
                "blocks": blocks_hit,
            }
    if not best:
        return None
    page_counts: Dict[int, int] = {}
    for page_index, _line, _token in best["matched"]:
        page_counts[page_index] = page_counts.get(page_index, 0) + 1
    page = max(page_counts, key=page_counts.get)
    lines: List[Dict[str, Any]] = []
    for page_index, line, _token in best["matched"]:
        if page_index == page and line not in lines:
            lines.append(line)
    if not lines:
        return None
    page_w, page_h = page_sizes.get(page, (595.0, 842.0))
    rects = []
    for line in lines:
        x0, y0, x1, y1 = line["bbox"]
        rects.append(
            [
                max(0.0, min(1.0, x0 / page_w)),
                max(0.0, min(1.0, y0 / page_h)),
                max(0.0, min(1.0, x1 / page_w)),
                max(0.0, min(1.0, y1 / page_h)),
            ]
        )
    text = " ".join(str(line.get("text") or "") for line in lines).strip()
    split_across_cells = len({item[1] for item in best["blocks"]}) > 1
    if not split_across_cells:
        for index in range(1, len(lines)):
            if not _same_text_flow(lines[index - 1], lines[index]):
                split_across_cells = True
                break
    return {
        "status": "found",
        "page": page,
        "rects": rects,
        "text": text,
        "matched_text": text,
        "matched_by": matched_by,
        "match_status": "token",
        "highlight_mode": "line",
        "term": term,
        "priority": priority,
        "score": best["score"],
        "bbox": [
            min(float(line["bbox"][0]) for line in lines),
            min(float(line["bbox"][1]) for line in lines),
            max(float(line["bbox"][2]) for line in lines),
            max(float(line["bbox"][3]) for line in lines),
        ],
        "lines": lines,
        "multi_page": len(best["pages"]) > 1,
        "split_across_cells": split_across_cells,
    }


def _refine_value_rects(
    doc: pymupdf.Document,
    location: Dict[str, Any],
    term: str,
) -> List[List[float]]:
    page_number = int(location.get("page") or 0)
    bbox = location.get("bbox")
    if page_number < 1 or page_number > doc.page_count or not bbox:
        return []
    page = doc[page_number - 1]
    clip = pymupdf.Rect(bbox)
    variants = []
    for value in (
        term,
        unicodedata.normalize("NFKC", term),
        unicodedata.normalize("NFKC", term).replace(" ", ""),
        unicodedata.normalize("NFKC", term).replace("=", "＝"),
        unicodedata.normalize("NFKC", term).replace("＝", "="),
    ):
        value = str(value or "").strip()
        if value and value not in variants:
            variants.append(value)
    rects: List[List[float]] = []
    page_w, page_h = float(page.rect.width), float(page.rect.height)
    for value in variants:
        try:
            hits = page.search_for(value, clip=clip)
        except Exception:
            hits = []
        for hit in hits:
            rect = [
                max(0.0, min(1.0, hit.x0 / page_w)),
                max(0.0, min(1.0, hit.y0 / page_h)),
                max(0.0, min(1.0, hit.x1 / page_w)),
                max(0.0, min(1.0, hit.y1 / page_h)),
            ]
            if rect not in rects:
                rects.append(rect)
        if rects:
            break
    return rects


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


def _line_location(
    found: Dict[str, Any],
    term: str,
    matched_by: str,
    priority: int,
) -> Dict[str, Any]:
    found = dict(found)
    found.update(
        {
            "term": term,
            "priority": priority,
            "matched_text": found.get("text") or "",
            "match_status": "section"
            if matched_by in ("section", "fallback")
            else "exact",
            "highlight_mode": "line",
            "multi_line": False,
            "multi_page": False,
            "split_across_cells": False,
        }
    )
    return found


def _locate_finding(
    pages: List[List[Dict[str, Any]]],
    sentences: List[Dict[str, Any]],
    page_sizes: Dict[int, Tuple[float, float]],
    image_pages: List[int],
    finding: Dict[str, Any],
    evidence: List[Dict[str, Any]],
    doc: Optional[pymupdf.Document] = None,
) -> Optional[Dict[str, Any]]:
    primary_candidates: List[Dict[str, Any]] = []
    fallback_candidates: List[Dict[str, Any]] = []

    for ev in evidence:
        terms = _location_terms(finding, ev)
        primary = sorted(
            [item for item in terms if item[2] >= 50],
            key=lambda item: -item[2],
        )
        fallback = sorted(
            [item for item in terms if item[2] < 50],
            key=lambda item: -item[2],
        )

        for term, matched_by, priority in primary:
            found = _find_sentence(sentences, page_sizes, term, matched_by, priority)
            if not found:
                line = _find_term(pages, page_sizes, term, matched_by)
                found = _line_location(line, term, matched_by, priority) if line else None
            if found:
                primary_candidates.append(found)

        if not primary_candidates:
            for term, matched_by, priority in primary:
                found = _find_token_across_lines(
                    pages, page_sizes, term, matched_by, priority
                )
                if found:
                    primary_candidates.append(found)

        if primary_candidates:
            continue

        for term, matched_by, priority in fallback:
            found = _find_sentence(sentences, page_sizes, term, matched_by, priority)
            if not found:
                line = _find_term(pages, page_sizes, term, matched_by)
                found = _line_location(line, term, matched_by, priority) if line else None
            if found:
                fallback_candidates.append(found)

    candidates = primary_candidates or fallback_candidates
    if candidates:
        best = max(
            candidates,
            key=lambda item: (
                item.get("priority", 0),
                item.get("score", 0),
                len(item.get("rects") or []),
            ),
        )
        if doc is not None and best.get("matched_by") in {
            "expected",
            "found",
            "assessment_value",
            "value",
            "evidence_value",
            "evidence_quote",
            "evidence_text",
            "quote",
            "comparison_quote",
            "exact_quote",
            "assessment_text",
            "assessment_quote",
        }:
            best["value_text"] = best.get("term") or ""
            best["value_rects"] = _refine_value_rects(doc, best, best.get("term") or "")
        else:
            best["value_text"] = ""
            best["value_rects"] = []
        best["multi_page"] = bool(best.get("multi_page"))
        best["split_across_cells"] = bool(best.get("split_across_cells"))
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
                "matched_text": "",
                "matched_by": "event_page",
                "match_status": "approximate",
                "highlight_mode": "line",
                "term": "",
                "value_text": "",
                "value_rects": [],
                "multi_page": False,
                "split_across_cells": False,
            }

    # Image-based evidence: point at the first page that contains images.
    if keys & {"images", "photos"} and image_pages:
        return {
            "status": "found",
            "page": image_pages[0],
            "rects": [],
            "text": "",
            "matched_text": "",
            "matched_by": "images",
            "match_status": "section",
            "highlight_mode": "line",
            "term": "",
            "value_text": "",
            "value_rects": [],
            "multi_page": False,
            "split_across_cells": False,
        }

    return {
        "status": "not_found",
        "page": None,
        "rects": [],
        "text": "",
        "matched_text": "",
        "matched_by": None,
        "match_status": "not_found",
        "highlight_mode": "line",
        "term": "",
        "value_text": "",
        "value_rects": [],
        "multi_page": False,
        "split_across_cells": False,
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
    locations: List[Dict[str, Any]] = []
    headings: List[Dict[str, Any]] = []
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

        sentences = _page_sentences(pages)
        headings = _headings(pages)

        for finding_index, finding in enumerate(final.get("findings") or []):
            evidence = [
                ev
                for ev in (finding.get("evidence") or [])
                if evidence_role(ev.get("file")) == role
            ]
            if not evidence:
                continue
            location = _locate_finding(
                pages,
                sentences,
                page_sizes,
                image_pages,
                finding,
                evidence,
                doc,
            )
            locations.append(
                {
                    "finding_index": finding_index,
                    "check": finding.get("check"),
                    "severity": finding.get("severity"),
                    **location,
                    "match_status": location.get("match_status") or "not_found",
                    "highlight_mode": location.get("highlight_mode") or "line",
                    "matched_text": location.get("matched_text")
                    or location.get("text")
                    or "",
                    "term": location.get("term") or "",
                    "value_text": location.get("value_text") or "",
                    "value_rects": location.get("value_rects") or [],
                    "multi_page": bool(location.get("multi_page")),
                    "split_across_cells": bool(
                        location.get("split_across_cells")
                    ),
                }
            )

    payload = {
        "role": role,
        "index": index,
        "version": PREP_VERSION,
        "status": entry.get("status"),
        "pages": entry.get("pages") or len(pages),
        "findings": locations,
        "headings": headings,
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
        "request_uuid": entry.get("request_uuid"),
        "attempt": entry.get("attempt"),
        "requeued_from": entry.get("requeued_from"),
        "dify_run_id": entry.get("dify_run_id"),
        "dify_task_id": entry.get("dify_task_id"),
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
