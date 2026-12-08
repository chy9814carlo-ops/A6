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

_convert_lock = threading.Lock()

PREP_VERSION = 14


def _load_running_chrome_patterns() -> List[re.Pattern]:
    defaults = [r"^\d{1,3}$", r"^\*?\s*please\s+delete\s+as\s+appropriate\b"]
    profile_path = Path(__file__).resolve().parents[3] / "nodes" / "template_profile.json"
    patterns = defaults
    try:
        if profile_path.exists():
            data = json.loads(profile_path.read_text(encoding="utf-8"))
            loaded = data.get("running_chrome_patterns")
            if isinstance(loaded, list) and loaded:
                patterns = [str(p) for p in loaded if isinstance(p, str) and p.strip()]
    except Exception:
        patterns = defaults
    return [re.compile(p, re.IGNORECASE) for p in patterns]


_RUNNING_CHROME_RES = _load_running_chrome_patterns()
_STRONG_VALUE_RE = re.compile(
    r"https?://\S+"
    r"|\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b"
    r"|\bN\s*[=＝:]\s*\d+\b",
    re.IGNORECASE,
)
_BARE_VALUE_RE = re.compile(r"\d+(?:\.\d+)?%")
_JSON_SYNTAX_RE = re.compile(
    r'(?:"[^"]+"\s*:\s*(?:[\[{"0-9]|true|false|null)|\b\w+"\s*:\s*"|\[\s*\{|\}\s*\])',
    re.IGNORECASE,
)
_QUOTED_PHRASE_RE = re.compile(r"""['"「『“]([^'"「『”]{6,160})['"」』”]""")
_MAJOR_HEADING_RE = re.compile(
    r"^\s*(?:part\s+[a-z0-9]+|section\s+\d+|chapter\s+\d+|第[一二三四五六七八九十\d]+[部章節])\b",
    re.IGNORECASE,
)
_SUB_HEADING_RE = re.compile(r"^\s*(?:[IVXLCDM]+\.|[A-Z]\.|\d+\.)\s+")
_ROMAN_LABEL_RE = re.compile(r"^[IVXLCDM]+\.$")
_PERIOD_MONTH_RE = re.compile(
    r"\bmonths?\s*(\d{1,2})\s*(?:[-–—~]|to)\s*(\d{1,2})\b",
    re.IGNORECASE,
)
_PERIOD_QUARTER_RE = re.compile(
    r"\bq\s*(\d{1,2})(?:\s*(?:[-–—~]|to)\s*q?\s*(\d{1,2}))?\b",
    re.IGNORECASE,
)
_PIPE_KV_RE = re.compile(
    r"^\s*[A-Za-z][A-Za-z0-9 _/\-]{0,30}\s*[:：]\s*([0-9][0-9,./%\-]*)\s*$"
)
_PREFIXED_METRIC_RE = re.compile(
    r"^\s*(?:target|actual|planned|achieved|reported|expected)\s*[:：]\s*"
    r"[0-9][0-9,./%\-]*\s+(.{3,160}?)\s*\.?\s*$",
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
_URL_START_RE = re.compile(r"^\s*https?://", re.IGNORECASE)


def _same_text_flow(previous: Dict[str, Any], line: Dict[str, Any]) -> bool:
    """Conservative check that two PDF lines belong to the same cell/paragraph."""
    px0, py0, px1, py1 = previous["bbox"]
    x0, y0, x1, y1 = line["bbox"]
    prev_h = max(1.0, py1 - py0)
    line_h = max(1.0, y1 - y0)
    gap = y0 - py1
    if gap > max(8.0, 1.8 * max(prev_h, line_h)):
        return False
    prev_w = max(1.0, px1 - px0)
    line_w = max(1.0, x1 - x0)
    max_w = max(prev_w, line_w)
    left_aligned = abs(x0 - px0) <= max(24.0, 0.15 * max_w)
    prev_mid = 0.5 * (px0 + px1)
    line_mid = 0.5 * (x0 + x1)
    center_aligned = (
        abs(line_mid - prev_mid) <= 12.0
        and min(prev_w, line_w) >= 0.25 * max_w
    )
    if not (left_aligned or center_aligned):
        return False
    overlap = max(0.0, min(px1, x1) - max(px0, x0))
    min_width = max(1.0, min(prev_w, line_w))
    if overlap >= 0.15 * min_width:
        return True
    return abs(x0 - px0) <= 24.0


def _is_roman_heading_row(row: Dict[str, Any]) -> bool:
    """Detect a 2-cell hanging-indent Roman-numeral heading row (e.g. 'I. ...')."""
    lines = row.get("lines") or []
    if len(lines) != 2:
        return False
    first = str(lines[0].get("text") or "").strip()
    second = str(lines[1].get("text") or "").strip()
    if not _ROMAN_LABEL_RE.fullmatch(first):
        return False
    return 3 <= len(second) <= 150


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
    """Group PDF lines into sentence-like units, preserving multi-column table cells."""
    row_line_map: Dict[Tuple[int, Tuple[float, ...], str], Tuple[int, bool]] = {}
    for row_idx, row in enumerate(_page_rows(pages)):
        is_heading_row = _is_roman_heading_row(row)
        for rline in row.get("lines") or []:
            row_line_map[(row["page"], tuple(rline["bbox"]), rline["text"])] = (
                row_idx,
                is_heading_row,
            )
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
        # Maintain open vertical text flows per column so adjacent table columns
        # at the same y-coordinate never interleave and split wrapped cells.
        active_streams: List[List[Dict[str, Any]]] = []
        page_sentences: List[Dict[str, Any]] = []
        for line in ordered:
            y0 = float(line["bbox"][1])
            line_h = max(1.0, float(line["bbox"][3]) - y0)
            line_row_info = row_line_map.get(
                (page_index, tuple(line["bbox"]), line["text"])
            )
            line_in_table_row = line_row_info is not None and not line_row_info[1]
            still_open: List[List[Dict[str, Any]]] = []
            best_idx: Optional[int] = None
            best_dx: float = 1e9
            for stream in active_streams:
                previous = stream[-1]
                prev_h = max(1.0, float(previous["bbox"][3]) - float(previous["bbox"][1]))
                gap = y0 - float(previous["bbox"][3])
                if gap > max(12.0, 2.2 * max(prev_h, line_h)):
                    page_sentences.append(_sentence_from_lines(page_index, stream))
                    continue
                still_open.append(stream)
                prev_row_info = row_line_map.get(
                    (page_index, tuple(previous["bbox"]), previous["text"])
                )
                prev_in_table_row = prev_row_info is not None and not prev_row_info[1]
                cross_table_row = (
                    prev_in_table_row
                    and line_in_table_row
                    and prev_row_info[0] != line_row_info[0]
                    and gap > 0.65 * max(prev_h, line_h)
                )
                can_join = (
                    _same_text_flow(previous, line)
                    and not (not prev_in_table_row and line_in_table_row)
                    and not cross_table_row
                    and bool(previous.get("bold")) == bool(line.get("bold"))
                    and not _SENTENCE_END_RE.search(str(previous.get("text") or ""))
                    and not _CLOSING_BOUNDARY_RE.search(str(previous.get("text") or ""))
                    and abs(float(previous.get("size") or 0) - float(line.get("size") or 0)) <= 2.0
                    and not _BULLET_START_RE.match(str(line.get("text") or ""))
                    and not _URL_START_RE.match(str(line.get("text") or ""))
                )
                if can_join:
                    dx = abs(float(line["bbox"][0]) - float(previous["bbox"][0]))
                    if dx < best_dx:
                        best_dx = dx
                        best_idx = len(still_open) - 1
            active_streams = still_open
            if best_idx is not None:
                active_streams[best_idx].append(line)
            else:
                active_streams.append([line])
        for stream in active_streams:
            page_sentences.append(_sentence_from_lines(page_index, stream))
        page_sentences.sort(
            key=lambda item: (round(float(item["bbox"][1]), 1), float(item["bbox"][0]))
        )
        sentences.extend(page_sentences)
    return sentences


def _page_rows(pages: List[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Group horizontally aligned PDF lines into visual table rows (2+ cells)."""
    rows: List[Dict[str, Any]] = []
    for page_index, lines in enumerate(pages, 1):
        horizontal = [
            line for line in lines if abs(float((line.get("dir") or (1, 0))[1])) <= 0.1
        ]
        ordered = sorted(
            horizontal,
            key=lambda item: (
                0.5 * (float(item["bbox"][1]) + float(item["bbox"][3])),
                float(item["bbox"][0]),
            ),
        )
        groups: List[List[Dict[str, Any]]] = []
        for line in ordered:
            y0, y1 = float(line["bbox"][1]), float(line["bbox"][3])
            mid_y = 0.5 * (y0 + y1)
            line_h = max(1.0, y1 - y0)
            placed = False
            if groups:
                last = groups[-1]
                ref_y0 = min(float(item["bbox"][1]) for item in last)
                ref_y1 = max(float(item["bbox"][3]) for item in last)
                ref_mid = 0.5 * (ref_y0 + ref_y1)
                ref_h = max(1.0, ref_y1 - ref_y0)
                if abs(mid_y - ref_mid) <= 0.6 * min(line_h, ref_h):
                    last.append(line)
                    placed = True
            if not placed:
                groups.append([line])
        for group in groups:
            if len(group) < 2:
                continue
            group.sort(key=lambda item: float(item["bbox"][0]))
            row = _sentence_from_lines(page_index, group)
            row["is_row"] = True
            rows.append(row)
    return rows


def _looks_like_json(text: str) -> bool:
    return bool(_JSON_SYNTAX_RE.search(text or ""))


def _extract_clean_json_strings(text: str) -> List[str]:
    """Pull plain-text string values out of JSON-shaped LLM quotes."""
    raw = str(text or "")
    out: List[str] = []
    # Prefer values following ":" before falling back to any quoted string.
    for match in re.finditer(r':\s*"([^"]{6,200})"', raw):
        val = match.group(1).strip()
        if val and not _looks_like_json(val) and val not in out:
            out.append(val)
    if not out:
        for match in re.finditer(r'"([^"]{6,200})"', raw):
            val = match.group(1).strip()
            if val and not _looks_like_json(val) and val not in out:
                out.append(val)
    return out


def _extract_kv_quote_values(text: str) -> List[str]:
    """Extract ordered numeric values from pipe-delimited 'Key: Value | Key: Value' quotes."""
    raw = str(text or "").strip()
    if "|" not in raw:
        return []
    parts = [p.strip() for p in raw.split("|") if p.strip()]
    if len(parts) < 2:
        return []
    values: List[str] = []
    for part in parts:
        match = _PIPE_KV_RE.match(part)
        if not match:
            return []
        values.append(match.group(1).strip())
    return values


def _period_ranges(text: str) -> List[Tuple[int, int]]:
    """Normalize 'Month A-B' and 'Qa-Qb' period tokens to canonical (start_month, end_month)."""
    raw = str(text or "")
    ranges: List[Tuple[int, int]] = []
    for match in _PERIOD_MONTH_RE.finditer(raw):
        a, b = int(match.group(1)), int(match.group(2))
        if 1 <= a <= b <= 96 and (a, b) not in ranges:
            ranges.append((a, b))
    for match in _PERIOD_QUARTER_RE.finditer(raw):
        q1 = int(match.group(1))
        q2 = int(match.group(2)) if match.group(2) else q1
        if 1 <= q1 <= q2 <= 32:
            pair = ((q1 - 1) * 3 + 1, q2 * 3)
            if pair not in ranges:
                ranges.append(pair)
    return ranges


def _location_terms(
    finding: Dict[str, Any], evidence: Dict[str, Any]
) -> List[Tuple[str, str, int, bool]]:
    """Build search terms from the finding itself; zero hardcoded rules or templates.

    Each tuple is ``(term, matched_by, priority, scoped_only)``.
    ``scoped_only=True`` terms (such as ambiguous bare percentages) may only
    match inside a resolved section span, never globally across the document.
    """
    role = evidence_role(evidence.get("file"))
    terms: List[Tuple[str, str, int, bool]] = []
    seen = set()
    assessment = (
        finding.get("assessment") if isinstance(finding.get("assessment"), dict) else {}
    )

    def add(
        term: Any,
        matched_by: str,
        priority: int,
        allow_bare: bool = False,
        scoped_only: bool = False,
    ) -> None:
        text = re.sub(r"\s+", " ", str(term or "")).strip()
        if not text:
            return
        if len(text) > 400:
            text = text[:400]
        if re.fullmatch(r"\d{1,3}", text) and not allow_bare:
            return
        if _BARE_VALUE_RE.fullmatch(text):
            scoped_only = True
        key = _norm(text)
        if not key or key in seen:
            return
        seen.add(key)
        terms.append((text, matched_by, priority, scoped_only))

    def add_quote(raw_quote: Any, matched_by: str, priority: int) -> None:
        text = re.sub(r"\s+", " ", str(raw_quote or "")).strip()
        if not text:
            return
        has_ellipsis = bool(re.search(r"(?:\.{2,}|…)", text))
        has_json = _looks_like_json(text)
        if not has_json and not has_ellipsis:
            add(text, matched_by, priority)
            return
        if has_ellipsis:
            for part in re.split(r"(?:\.{2,}|…)", text):
                part = part.strip(" ,;:-")
                if len(part) >= 6 and not _looks_like_json(part):
                    add(part, matched_by, max(priority - 3, 70))
                elif _looks_like_json(part):
                    for inner in _extract_clean_json_strings(part):
                        add(inner, matched_by, min(priority - 15, 75))
            if not has_json:
                add(text, matched_by, max(priority - 5, 65))
            return
        # Raw JSON fragment without ellipsis: extract readable string values.
        for inner in _extract_clean_json_strings(text):
            add(inner, matched_by, min(priority - 15, 75))

    # Workflow-supplied per-evidence verbatim quote/text/value (highest trust).
    add_quote(evidence.get("quote"), "evidence_quote", 100)
    add_quote(evidence.get("text"), "evidence_text", 100)
    add(evidence.get("value"), "evidence_value", 98)

    if role == "report_final":
        add_quote(assessment.get("report_text"), "assessment_text", 98)
        add_quote(assessment.get("report_quote"), "assessment_quote", 98)
        add_quote(finding.get("quote"), "quote", 95)
        add(finding.get("expected"), "expected", 85)
        add(
            assessment.get("report_value"),
            "assessment_value",
            45,
            allow_bare=True,
            scoped_only=True,
        )
    elif role == "supporting_doc":
        add_quote(assessment.get("support_text"), "assessment_text", 98)
        add_quote(assessment.get("support_quote"), "assessment_quote", 98)
        add_quote(finding.get("comparison_quote"), "comparison_quote", 95)
        add_quote(finding.get("quote"), "quote", 90)
        add(finding.get("found"), "found", 85)
        add(
            assessment.get("support_value"),
            "assessment_value",
            45,
            allow_bare=True,
            scoped_only=True,
        )
    else:
        add_quote(finding.get("quote"), "quote", 95)
        add_quote(finding.get("comparison_quote"), "comparison_quote", 95)
        add(finding.get("expected"), "expected", 80)
        add(finding.get("found"), "found", 80)

    add_quote(finding.get("exact_quote"), "exact_quote", 95)

    # Scoped structured table terms from key-value quotes (e.g. "Target: 120 | Actual: 100")
    # and prefixed expected/found labels (e.g. "Target: 120 SEN youths recruited.").
    kv_values: List[str] = []
    for raw_q in (
        evidence.get("quote"),
        finding.get("quote"),
        finding.get("comparison_quote"),
    ):
        kv_values = _extract_kv_quote_values(raw_q)
        if kv_values:
            break
    row_labels: List[str] = []
    for raw_lbl in (finding.get("expected"), finding.get("found")):
        m_lbl = _PREFIXED_METRIC_RE.match(str(raw_lbl or ""))
        if m_lbl:
            lbl = re.sub(r"\s+", " ", m_lbl.group(1)).strip(" .,:;")
            if lbl and lbl not in row_labels:
                row_labels.append(lbl)
    kpi_match = re.fullmatch(
        r"[KM](\d+)", str(finding.get("kpi_id") or "").strip(), re.IGNORECASE
    )
    kpi_no = kpi_match.group(1) if kpi_match else ""
    if kv_values:
        joined_vals = " ".join(kv_values)
        for lbl in row_labels:
            add(f"{lbl} {joined_vals}", "quote_row", 82, scoped_only=True)
        if kpi_no:
            add(f"{kpi_no} {joined_vals}", "quote_row", 78, scoped_only=True)
        add(joined_vals, "quote_values", 76, scoped_only=True)
    for lbl in row_labels:
        add(lbl, "expected_label", 74, scoped_only=True)

    # Named quoted phrases inside `found` (e.g., "The 'Survey by...' record").
    for match in _QUOTED_PHRASE_RE.findall(str(finding.get("found") or "")):
        if not _looks_like_json(match):
            add(match, "found_phrase", 70)

    # Self-identifying values (URLs, full dates, N=<count>): high signal.
    for raw in (
        evidence.get("value"),
        evidence.get("quote"),
        finding.get("expected"),
        finding.get("found"),
        finding.get("quote"),
        finding.get("comparison_quote"),
    ):
        for match in _STRONG_VALUE_RE.findall(str(raw or "")):
            add(match, "value", 65)

    # Ambiguous bare percentages: allowed ONLY inside a matched section span.
    for raw in (
        evidence.get("value"),
        finding.get("expected"),
        finding.get("found"),
        finding.get("quote"),
        finding.get("comparison_quote"),
    ):
        for match in _BARE_VALUE_RE.findall(str(raw or "")):
            add(match, "value", 35, scoped_only=True)

    add(_subject_name(finding.get("subject")), "subject", 55)
    section_text = str(evidence.get("section") or "").strip()
    if section_text:
        add(section_text, "section", 20)
        # Generic compound-label fallback (e.g., "<left-col activity> - <right-col item>"):
        # keep the trailing specific segment when the combined label isn't verbatim.
        for sep in (" - ", " — ", " – "):
            if sep in section_text:
                tail = section_text.rsplit(sep, 1)[-1].strip()
                if len(tail) >= 3:
                    add(tail, "section", 18)
                break
    else:
        key_text = str(evidence.get("section_key") or "").replace("_", " ").strip()
        if key_text:
            add(key_text, "section", 15)
    return terms


def _find_sentence(
    sentences: List[Dict[str, Any]],
    page_sizes: Dict[int, Tuple[float, float]],
    term: str,
    matched_by: str,
    priority: int,
) -> Optional[Dict[str, Any]]:
    clean_term = re.sub(r"^(?:\.{2,}|…|\s)+|(?:\.{2,}|…|\s)+$", "", term or "")
    target = _norm(clean_term)
    target_compact = _compact(clean_term)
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
    # Multi-sentence quote fallback: match contiguous windows of 2..8 sentences
    # on the same page, preferring the fewest sentences containing the quote.
    if (best is None or best["match_status"] not in ("exact", "compact")) and len(sentences) >= 2:
        by_page: Dict[int, List[Dict[str, Any]]] = {}
        for s in sentences:
            if not s.get("is_row"):
                by_page.setdefault(int(s["page"]), []).append(s)
        multi_best: Optional[Dict[str, Any]] = None
        for page_num, p_sents in by_page.items():
            n = len(p_sents)
            if n < 2:
                continue
            max_w = min(8, n)
            for win in range(2, max_w + 1):
                for idx in range(n - win + 1):
                    chunk = p_sents[idx : idx + win]
                    joined_text = " ".join(c["text"] for c in chunk)
                    joined_norm = _norm(joined_text)
                    joined_compact = _compact(joined_text)
                    m_score = 0.0
                    m_status = ""
                    if target and target in joined_norm:
                        m_score = 98.0 - 0.5 * (win - 1)
                        m_status = "exact"
                    elif target_compact in joined_compact:
                        m_score = 93.0 - 0.5 * (win - 1)
                        m_status = "compact"
                    if not m_score:
                        continue
                    if multi_best is None or m_score > multi_best["score"]:
                        combined_lines = [l for c in chunk for l in c["lines"]]
                        multi_best = {
                            "sentence": _sentence_from_lines(page_num, combined_lines),
                            "score": m_score,
                            "match_status": m_status,
                        }
        if multi_best is not None and (best is None or multi_best["score"] > best["score"]):
            best = multi_best
        # Cross-page quote fallback: handle a sentence or multi-sentence quote
        # split across a page boundary (tail of page p + head of page p+1,
        # skipping repeated running headers/footers like page numbers or "*Please delete").
        if (best is None or best["match_status"] not in ("exact", "compact")) and len(target_compact) >= 24:
            page_nums = sorted(by_page.keys())
            cross_best: Optional[Dict[str, Any]] = None
            for p_idx in range(len(page_nums) - 1):
                p_cur, p_nxt = page_nums[p_idx], page_nums[p_idx + 1]
                if p_nxt != p_cur + 1:
                    continue
                def _is_running_chrome(s: Dict[str, Any]) -> bool:
                    st = s["text"].strip()
                    return any(rx.search(st) for rx in _RUNNING_CHROME_RES)

                cur_sents = [s for s in by_page[p_cur] if not _is_running_chrome(s)]
                nxt_sents = [s for s in by_page[p_nxt] if not _is_running_chrome(s)]
                if not cur_sents or not nxt_sents:
                    continue
                tail_pool = cur_sents[-3:]
                head_pool = nxt_sents[:3]
                for t_cnt in range(1, len(tail_pool) + 1):
                    t_chunk = tail_pool[-t_cnt:]
                    t_lines = [l for c in t_chunk for l in c["lines"]]
                    t_text = " ".join(c["text"] for c in t_chunk)
                    for h_cnt in range(1, len(head_pool) + 1):
                        h_chunk = head_pool[:h_cnt]
                        h_text = " ".join(c["text"] for c in h_chunk)
                        joined_text = f"{t_text} {h_text}"
                        joined_norm = _norm(joined_text)
                        joined_compact = _compact(joined_text)
                        c_score = 0.0
                        c_status = ""
                        if target and target in joined_norm:
                            c_score = 96.0 - 0.5 * (t_cnt + h_cnt - 2)
                            c_status = "exact"
                        elif target_compact in joined_compact:
                            c_score = 91.0 - 0.5 * (t_cnt + h_cnt - 2)
                            c_status = "compact"
                        if not c_score:
                            continue
                        # Narrow tail lines on p_cur to lines starting at the quote's prefix
                        chosen_lines = t_lines
                        probe = target_compact[: min(24, len(target_compact))]
                        for start_i in range(len(t_lines)):
                            sub_compact = _compact(" ".join(l["text"] for l in t_lines[start_i:]))
                            if probe and probe in sub_compact:
                                chosen_lines = t_lines[start_i:]
                            else:
                                break
                        # If the quote starts on p_nxt (none of its prefix is on p_cur), skip cross-page
                        if not _compact(" ".join(l["text"] for l in chosen_lines)):
                            continue
                        if probe and probe not in _compact(" ".join(l["text"] for l in chosen_lines) + " " + h_text):
                            continue
                        if cross_best is None or c_score > cross_best["score"]:
                            cross_best = {
                                "sentence": _sentence_from_lines(p_cur, chosen_lines),
                                "score": c_score,
                                "match_status": c_status,
                                "multi_page": True,
                            }
            if cross_best is not None and (best is None or cross_best["score"] > best["score"]):
                best = cross_best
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
        "highlight_mode": "cell" if sentence.get("is_row") else "sentence",
        "term": term,
        "priority": priority,
        "score": best["score"],
        "bbox": sentence["bbox"],
        "lines": sentence["lines"],
        "multi_line": len(sentence["lines"]) > 1,
        "multi_page": bool(best.get("multi_page")),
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
        span_gap = max(0, (position - start) - (len(target_tokens) - 1))
        score = 50.0 + min(20.0, len(target_tokens) * 3.0)
        score -= 5.0 * (len(pages_hit) - 1)
        score -= 2.0 * max(0, len(blocks_hit) - 1)
        score -= 0.5 * span_gap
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
    extra_values: Optional[List[str]] = None,
    clip_bbox: Optional[List[float]] = None,
) -> List[List[float]]:
    page_number = int(location.get("page") or 0)
    bbox = clip_bbox or location.get("bbox")
    if page_number < 1 or page_number > doc.page_count or not bbox:
        return []
    page = doc[page_number - 1]
    clip = pymupdf.Rect(
        float(bbox[0]) - 1.0,
        float(bbox[1]) - 1.0,
        float(bbox[2]) + 1.0,
        float(bbox[3]) + 1.0,
    )

    def _search_one(candidate: str) -> List[List[float]]:
        variants = []
        for value in (
            candidate,
            unicodedata.normalize("NFKC", candidate),
            unicodedata.normalize("NFKC", candidate).replace(" ", ""),
            unicodedata.normalize("NFKC", candidate).replace("=", "＝"),
            unicodedata.normalize("NFKC", candidate).replace("＝", "="),
        ):
            value = str(value or "").strip()
            if value and value not in variants:
                variants.append(value)
        found_rects: List[List[float]] = []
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
                if rect not in found_rects:
                    found_rects.append(rect)
            if found_rects:
                break
        return found_rects

    rects: List[List[float]] = []
    # Prefer explicit fine-grained values (e.g., dates or N=47) when provided.
    for val in extra_values or []:
        parts = [
            p.strip()
            for p in re.split(r"\s+(?:to|–|—|-|至|/)\s+", str(val or ""), flags=re.I)
            if p and p.strip()
        ]
        if len(parts) >= 2:
            for part in parts:
                for rect in _search_one(part):
                    if rect not in rects:
                        rects.append(rect)
        else:
            for rect in _search_one(val):
                if rect not in rects:
                    rects.append(rect)
    if rects:
        return rects
    if term:
        parts = [
            p.strip()
            for p in re.split(r"\s+(?:to|–|—|-|至|/)\s+", str(term), flags=re.I)
            if p and p.strip()
        ]
        direct = _search_one(term)
        if direct:
            return direct
        if len(parts) >= 2:
            for part in parts:
                for rect in _search_one(part):
                    if rect not in rects:
                        rects.append(rect)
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
    target_tokens = [
        token
        for token in re.split(r"[^0-9a-zA-Z\u4e00-\u9fff]+", target)
        if token
    ]

    candidates: List[Dict[str, Any]] = []
    for page_index, lines in enumerate(pages, 1):
        page_w, page_h = page_sizes.get(page_index, (595.0, 842.0))
        for line in lines:
            text_norm = line["norm"]
            text_c = line["compact"]
            score = 0
            match_status = ""
            if text_norm == target or text_c == target_c:
                score, match_status = 100, "exact"
            elif target and target in text_norm:
                score, match_status = 85, "exact"
            elif target_c in text_c:
                score, match_status = 80, "compact"
            elif target and text_norm in target and len(text_norm) >= len(target) * 0.75:
                score, match_status = 60, "exact"
            elif len(target_tokens) >= 2:
                # Require ALL target tokens in order (no unordered bag-of-words
                # that would let "12 month" match "Month 7-12").
                line_tokens = [
                    token
                    for token in re.split(r"[^0-9a-zA-Z\u4e00-\u9fff]+", text_norm)
                    if token
                ]
                pos = -1
                ordered = True
                for token in target_tokens:
                    try:
                        pos = line_tokens.index(token, pos + 1)
                    except ValueError:
                        ordered = False
                        break
                if ordered:
                    score = 55 + min(15, len(target_tokens) * 3)
                    match_status = "token"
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
                    "match_status": match_status,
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
        "match_status": best["match_status"],
        "score": best["total"],
        "bbox": best["bbox"],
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
    default_status = (
        "section" if matched_by in ("section", "fallback") else found.get("match_status") or "exact"
    )
    found.update(
        {
            "term": term,
            "priority": priority,
            "matched_text": found.get("text") or "",
            "match_status": default_status,
            "highlight_mode": "line",
            "multi_line": False,
            "multi_page": False,
            "split_across_cells": False,
        }
    )
    return found


def _section_spans(
    pages: List[List[Dict[str, Any]]],
    page_sizes: Dict[int, Tuple[float, float]],
) -> List[Dict[str, Any]]:
    """Derive structural section spans dynamically from PDF typography and headings."""
    sizes = [line["size"] for lines in pages for line in lines]
    if not sizes:
        return []
    sizes.sort()
    median = sizes[len(sizes) // 2] or 10.0

    # Identify lines that sit alone (not inside multi-cell horizontal rows) so
    # table headers like "Target" / "Actual" don't become section boundaries.
    page_rows = _page_rows(pages)
    row_line_ids = set()
    for row in page_rows:
        for line in row.get("lines") or []:
            row_line_ids.add((row["page"], tuple(line["bbox"]), line["text"]))

    headings: List[Dict[str, Any]] = []
    for page_index, lines in enumerate(pages, 1):
        ordered = sorted(
            lines, key=lambda item: (round(float(item["bbox"][1]), 1), float(item["bbox"][0]))
        )
        for line in ordered:
            text = line["text"].strip()
            if not (3 <= len(text) <= 140):
                continue
            if re.fullmatch(r"[\d\W_]+", text):
                continue
            if abs(float((line.get("dir") or (1, 0))[1])) > 0.1:
                continue
            if not (
                line["bold"]
                or line["size"] >= median * 1.15
                or _MAJOR_HEADING_RE.match(text)
            ):
                continue
            if (page_index, tuple(line["bbox"]), line["text"]) in row_line_ids:
                continue
            if _MAJOR_HEADING_RE.match(text) or line["size"] >= median * 1.35:
                level = 1
            elif _SUB_HEADING_RE.match(text) or line["size"] >= median * 1.15:
                level = 2
            else:
                level = 3
            headings.append(
                {
                    "page": page_index,
                    "y0": float(line["bbox"][1]),
                    "y1": float(line["bbox"][3]),
                    "bbox": line["bbox"],
                    "text": text,
                    "norm": _norm(text),
                    "compact": _compact(text),
                    "level": level,
                }
            )

    # Also recognize hanging-indent Roman-numeral sub-section headings (e.g.
    # "I. Accumulative achievement of Key Performance Indicators") that PDF
    # layout splits into two lines at the same y-coordinate.
    for row in page_rows:
        if not _is_roman_heading_row(row):
            continue
        text = str(row.get("text") or "").strip()
        if not (6 <= len(text) <= 160):
            continue
        headings.append(
            {
                "page": int(row["page"]),
                "y0": float(row["bbox"][1]),
                "y1": float(row["bbox"][3]),
                "bbox": row["bbox"],
                "text": text,
                "norm": row["norm"],
                "compact": row["compact"],
                "level": 2,
            }
        )

    headings.sort(key=lambda item: (item["page"], item["y0"]))

    spans: List[Dict[str, Any]] = []
    total_pages = len(pages)
    for idx, heading in enumerate(headings):
        end_page = total_pages
        end_y = float(page_sizes.get(total_pages, (595.0, 842.0))[1])
        for nxt in headings[idx + 1 :]:
            if nxt["level"] <= heading["level"]:
                end_page = nxt["page"]
                end_y = nxt["y0"]
                break
        spans.append(
            {
                "heading": heading,
                "start_page": heading["page"],
                "start_y": heading["y0"],
                "end_page": end_page,
                "end_y": end_y,
            }
        )
    return spans


def _resolve_section_scope(
    spans: List[Dict[str, Any]],
    evidence: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Match an evidence item's section label to a dynamic PDF heading span."""
    raw_section = str(evidence.get("section") or "").strip()
    raw_key = str(evidence.get("section_key") or "").replace("_", " ").strip()
    needles = [n for n in (raw_section, raw_key if not raw_section else "") if n]
    if not needles or not spans:
        return None
    best: Optional[Tuple[float, Dict[str, Any]]] = None
    for needle in needles:
        target = _norm(needle)
        target_c = _compact(needle)
        target_tokens = [
            t for t in re.split(r"[^0-9a-zA-Z\u4e00-\u9fff]+", target) if len(t) > 1
        ]
        for span in spans:
            h = span["heading"]
            score = 0.0
            if h["norm"] == target or (target_c and h["compact"] == target_c):
                score = 100.0
            elif target and target in h["norm"]:
                score = 90.0
            elif h["norm"] and h["norm"] in target and len(h["norm"]) >= 6:
                score = 85.0
            elif target_c and len(target_c) >= 6 and target_c in h["compact"]:
                score = 82.0
            elif len(target_tokens) >= 2:
                h_tokens = set(
                    t for t in re.split(r"[^0-9a-zA-Z\u4e00-\u9fff]+", h["norm"]) if len(t) > 1
                )
                overlap = sum(1 for t in target_tokens if t in h_tokens)
                ratio = overlap / len(target_tokens)
                if ratio >= 0.75:
                    score = 70.0 + ratio * 10.0
            if score and (best is None or score > best[0]):
                best = (score, span)
    return best[1] if best else None


def _in_scope(page: int, bbox: List[float], scope: Dict[str, Any]) -> bool:
    if page < scope["start_page"] or page > scope["end_page"]:
        return False
    y_mid = 0.5 * (float(bbox[1]) + float(bbox[3]))
    if page == scope["start_page"] and y_mid < scope["start_y"] - 2.0:
        return False
    if page == scope["end_page"] and y_mid >= scope["end_y"] - 1.0:
        return False
    return True


def _heading_location(
    span: Dict[str, Any],
    page_sizes: Dict[int, Tuple[float, float]],
    term: str,
) -> Dict[str, Any]:
    h = span["heading"]
    page = h["page"]
    page_w, page_h = page_sizes.get(page, (595.0, 842.0))
    x0, y0, x1, y1 = h["bbox"]
    rect = [
        max(0.0, min(1.0, x0 / page_w)),
        max(0.0, min(1.0, y0 / page_h)),
        max(0.0, min(1.0, x1 / page_w)),
        max(0.0, min(1.0, y1 / page_h)),
    ]
    return {
        "status": "found",
        "page": page,
        "rects": [rect],
        "text": h["text"],
        "matched_text": h["text"],
        "matched_by": "section",
        "match_status": "section",
        "highlight_mode": "line",
        "term": term or h["text"],
        "priority": 20,
        "score": 100.0,
        "bbox": h["bbox"],
        "multi_line": False,
        "multi_page": False,
        "split_across_cells": False,
    }


def _find_period_columns(
    page: int,
    row_y0: float,
    rows: List[Dict[str, Any]],
) -> Optional[Tuple[float, List[Tuple[float, float, set]]]]:
    """Find multi-period column intervals from the nearest period header row above."""
    above = [
        r
        for r in rows
        if int(r["page"]) == page and float(r["bbox"][3]) <= row_y0 + 2.0
    ]
    above.sort(key=lambda r: float(r["bbox"][1]), reverse=True)
    for row in above:
        if row_y0 - float(row["bbox"][1]) > 260.0:
            break
        if _is_roman_heading_row(row):
            break
        period_cells: List[Tuple[Dict[str, Any], set]] = []
        distinct_periods = set()
        for cell in row.get("lines") or []:
            pranges = set(_period_ranges(cell.get("text") or ""))
            if pranges:
                period_cells.append((cell, pranges))
                distinct_periods.update(pranges)
        if len(period_cells) >= 2 and len(distinct_periods) >= 2:
            period_cells.sort(key=lambda item: float(item[0]["bbox"][0]))
            first_col_x0 = float(period_cells[0][0]["bbox"][0]) - 10.0
            intervals: List[Tuple[float, float, set]] = []
            for idx, (cell, pranges) in enumerate(period_cells):
                if idx == 0:
                    col_x0 = first_col_x0
                else:
                    prev_x1 = float(period_cells[idx - 1][0]["bbox"][2])
                    curr_x0 = float(cell["bbox"][0])
                    col_x0 = (
                        0.5 * (prev_x1 + curr_x0)
                        if prev_x1 < curr_x0
                        else curr_x0 - 4.0
                    )
                if idx + 1 < len(period_cells):
                    curr_x1 = float(cell["bbox"][2])
                    next_x0 = float(period_cells[idx + 1][0]["bbox"][0])
                    col_x1 = (
                        0.5 * (curr_x1 + next_x0)
                        if curr_x1 < next_x0
                        else next_x0 - 4.0
                    )
                else:
                    col_x1 = float("inf")
                intervals.append((col_x0, col_x1, pranges))
            return first_col_x0, intervals
    return None


def _narrow_row_to_period(
    best: Dict[str, Any],
    rows: List[Dict[str, Any]],
    finding: Dict[str, Any],
    page_sizes: Dict[int, Tuple[float, float]],
) -> Optional[List[float]]:
    """When a matched table row sits under multi-period columns, keep only label + target period cells."""
    if best.get("highlight_mode") != "cell":
        return None
    lines = best.get("lines") or []
    if len(lines) < 3:
        return None
    target_periods = set(
        _period_ranges(
            str(finding.get("period") or finding.get("assessed_period") or "")
        )
    )
    if not target_periods:
        return None
    found_cols = _find_period_columns(int(best["page"]), float(best["bbox"][1]), rows)
    if not found_cols:
        return None
    first_col_x0, intervals = found_cols
    matched_interval = None
    for col_x0, col_x1, pranges in intervals:
        if pranges & target_periods:
            matched_interval = (col_x0, col_x1)
            break
    if not matched_interval:
        return None
    col_x0, col_x1 = matched_interval
    label_lines = [
        line for line in lines if float(line["bbox"][2]) <= first_col_x0 + 4.0
    ]
    period_lines = [
        line
        for line in lines
        if col_x0 <= 0.5 * (float(line["bbox"][0]) + float(line["bbox"][2])) < col_x1
    ]
    if not period_lines:
        return None
    kept = sorted(label_lines + period_lines, key=lambda l: float(l["bbox"][0]))
    page_w, page_h = page_sizes.get(int(best["page"]), (595.0, 842.0))
    best["lines"] = kept
    best["rects"] = [
        [
            max(0.0, min(1.0, float(line["bbox"][0]) / page_w)),
            max(0.0, min(1.0, float(line["bbox"][1]) / page_h)),
            max(0.0, min(1.0, float(line["bbox"][2]) / page_w)),
            max(0.0, min(1.0, float(line["bbox"][3]) / page_h)),
        ]
        for line in kept
    ]
    best["bbox"] = [
        min(float(line["bbox"][0]) for line in kept),
        min(float(line["bbox"][1]) for line in kept),
        max(float(line["bbox"][2]) for line in kept),
        max(float(line["bbox"][3]) for line in kept),
    ]
    joined = re.sub(
        r"\s+", " ", " ".join(str(line.get("text") or "").strip() for line in kept)
    ).strip()
    best["text"] = joined
    best["matched_text"] = joined
    best["multi_line"] = len(kept) > 1
    return [
        min(float(line["bbox"][0]) for line in period_lines),
        min(float(line["bbox"][1]) for line in period_lines),
        max(float(line["bbox"][2]) for line in period_lines),
        max(float(line["bbox"][3]) for line in period_lines),
    ]


_MATCH_TIER = {
    "exact": 4,
    "compact": 3,
    "token": 2,
    "fuzzy": 1,
    "section": 0,
    "approximate": 0,
}


def _locate_finding(
    pages: List[List[Dict[str, Any]]],
    sentences: List[Dict[str, Any]],
    page_sizes: Dict[int, Tuple[float, float]],
    image_pages: List[int],
    finding: Dict[str, Any],
    evidence: List[Dict[str, Any]],
    doc: Optional[pymupdf.Document] = None,
    rows: Optional[List[Dict[str, Any]]] = None,
    spans: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    if rows is None:
        rows = _page_rows(pages)
    if spans is None:
        spans = _section_spans(pages, page_sizes)

    scoped_candidates: List[Dict[str, Any]] = []
    global_candidates: List[Dict[str, Any]] = []
    fallback_candidates: List[Dict[str, Any]] = []

    def _search_units(
        target_sentences: List[Dict[str, Any]],
        target_rows: List[Dict[str, Any]],
        target_pages: List[List[Dict[str, Any]]],
        term: str,
        matched_by: str,
        priority: int,
        allow_cross_line: bool = True,
    ) -> Optional[Dict[str, Any]]:
        sent_hit = _find_sentence(target_sentences, page_sizes, term, matched_by, priority)
        row_hit = _find_sentence(target_rows, page_sizes, term, matched_by, priority)
        if sent_hit and row_hit:
            # Prefer exact/compact sentence if it scored >= row; prefer row when
            # row captures a multi-cell match that single sentences missed or
            # scored lower on.
            if (
                _MATCH_TIER.get(row_hit.get("match_status", ""), 0),
                row_hit.get("score", 0),
            ) > (
                _MATCH_TIER.get(sent_hit.get("match_status", ""), 0),
                sent_hit.get("score", 0),
            ):
                return row_hit
            return sent_hit
        if sent_hit:
            return sent_hit
        if row_hit:
            return row_hit
        line = _find_term(target_pages, page_sizes, term, matched_by)
        if line:
            return _line_location(line, term, matched_by, priority)
        if allow_cross_line:
            return _find_token_across_lines(
                target_pages, page_sizes, term, matched_by, priority
            )
        return None

    for ev in evidence:
        terms = _location_terms(finding, ev)
        scope = _resolve_section_scope(spans, ev)
        primary_terms = sorted(
            [item for item in terms if item[2] >= 35],
            key=lambda item: -item[2],
        )
        section_terms = sorted(
            [item for item in terms if item[2] < 35],
            key=lambda item: -item[2],
        )

        ev_scoped_hits: List[Dict[str, Any]] = []
        if scope is not None:
            scoped_sents = [
                s for s in sentences if _in_scope(s["page"], s["bbox"], scope)
            ]
            scoped_rows = [
                r for r in rows if _in_scope(r["page"], r["bbox"], scope)
            ]
            scoped_pages = [
                [l for l in lines if _in_scope(p_idx, l["bbox"], scope)]
                for p_idx, lines in enumerate(pages, 1)
            ]
            for term, matched_by, priority, _scoped_only in primary_terms:
                hit = _search_units(
                    scoped_sents,
                    scoped_rows,
                    scoped_pages,
                    term,
                    matched_by,
                    priority,
                )
                if hit:
                    hit["_in_scope"] = 1
                    hit["_ev_value"] = ev.get("value") or ""
                    ev_scoped_hits.append(hit)

        if ev_scoped_hits:
            scoped_candidates.extend(ev_scoped_hits)
            continue

        # Global search:
        # - Never allow `scoped_only` (ambiguous bare percentages) globally.
        # - When a section scope WAS resolved, only allow high-confidence verbatim
        #   matches (`priority >= 65` and exact/compact) to escape the section.
        ev_global_hits: List[Dict[str, Any]] = []
        for term, matched_by, priority, scoped_only in primary_terms:
            if scoped_only or priority < 50:
                continue
            if scope is not None and priority < 65:
                continue
            hit = _search_units(
                sentences,
                rows,
                pages,
                term,
                matched_by,
                priority,
                allow_cross_line=(scope is None),
            )
            if not hit:
                continue
            if scope is not None and hit.get("match_status") not in ("exact", "compact"):
                continue
            hit["_in_scope"] = 0
            hit["_ev_value"] = ev.get("value") or ""
            ev_global_hits.append(hit)

        if ev_global_hits:
            global_candidates.extend(ev_global_hits)
            # If global hits are all weak fuzzy matches, still check section_terms
            # so an exact section-text match can outrank a fuzzy fallback.
            if any(
                _MATCH_TIER.get(h.get("match_status") or "", 0) >= 2
                for h in ev_global_hits
            ):
                continue

        # Section fallback: prefer the resolved heading span, else search section text.
        if scope is not None:
            fallback_candidates.append(
                _heading_location(scope, page_sizes, str(ev.get("section") or ""))
            )
            continue

        for term, matched_by, priority, _scoped_only in section_terms:
            hit = _search_units(
                sentences,
                rows,
                pages,
                term,
                matched_by,
                priority,
                allow_cross_line=False,
            )
            if hit:
                hit["_in_scope"] = 0
                fallback_candidates.append(hit)

    candidates = scoped_candidates or (global_candidates + fallback_candidates)
    if candidates:
        best = max(
            candidates,
            key=lambda item: (
                item.get("_in_scope", 0),
                1 if _MATCH_TIER.get(item.get("match_status") or "", 0) >= 2 else 0,
                item.get("priority", 0),
                _MATCH_TIER.get(item.get("match_status") or "", 0),
                item.get("score", 0),
                len(item.get("rects") or []),
            ),
        )
        ev_value = str(best.pop("_ev_value", "") or "")
        best.pop("_in_scope", None)
        period_clip = _narrow_row_to_period(best, rows, finding, page_sizes)
        if doc is not None and best.get("matched_by") in {
            "expected",
            "expected_label",
            "found",
            "found_phrase",
            "assessment_value",
            "value",
            "evidence_value",
            "evidence_quote",
            "evidence_text",
            "quote",
            "quote_row",
            "quote_values",
            "comparison_quote",
            "exact_quote",
            "assessment_text",
            "assessment_quote",
        }:
            extra_vals: List[str] = []
            if ev_value:
                extra_vals.append(ev_value)
            for q_raw in (
                finding.get("quote"),
                finding.get("comparison_quote"),
            ):
                for val in _extract_kv_quote_values(q_raw):
                    if val not in extra_vals:
                        extra_vals.append(val)
            for v in _STRONG_VALUE_RE.findall(str(best.get("term") or "")):
                if v not in extra_vals:
                    extra_vals.append(v)
            best["value_text"] = (
                ev_value
                or (" / ".join(extra_vals) if extra_vals else "")
                or best.get("term")
                or ""
            )
            best["value_rects"] = _refine_value_rects(
                doc,
                best,
                best.get("term") or "",
                extra_values=extra_vals,
                clip_bbox=period_clip,
            )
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
            if not (
                line["bold"]
                or line["size"] >= median * 1.15
                or _MAJOR_HEADING_RE.match(text)
            ):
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
        rows = _page_rows(pages)
        spans = _section_spans(pages, page_sizes)
        headings = _headings(pages)

        for finding_index, finding in enumerate(final.get("findings") or []):
            role_ev_pairs = [
                (ev_idx, ev)
                for ev_idx, ev in enumerate(finding.get("evidence") or [])
                if evidence_role(ev.get("file")) == role
            ]
            if not role_ev_pairs:
                continue
            evidence = [ev for _, ev in role_ev_pairs]
            location = _locate_finding(
                pages,
                sentences,
                page_sizes,
                image_pages,
                finding,
                evidence,
                doc,
                rows=rows,
                spans=spans,
            )
            evidence_locations = []
            if len(role_ev_pairs) == 1:
                ev_idx, ev = role_ev_pairs[0]
                evidence_locations.append(
                    {
                        "evidence_index": ev_idx,
                        "section": str(ev.get("section") or ""),
                        **location,
                        "match_status": location.get("match_status") or "not_found",
                        "highlight_mode": location.get("highlight_mode") or "line",
                        "matched_text": location.get("matched_text")
                        or location.get("text")
                        or "",
                        "value_rects": location.get("value_rects") or [],
                        "multi_page": bool(location.get("multi_page")),
                        "split_across_cells": bool(
                            location.get("split_across_cells")
                        ),
                    }
                )
            else:
                for ev_idx, ev in role_ev_pairs:
                    ev_loc = _locate_finding(
                        pages,
                        sentences,
                        page_sizes,
                        image_pages,
                        finding,
                        [ev],
                        doc,
                        rows=rows,
                        spans=spans,
                    )
                    evidence_locations.append(
                        {
                            "evidence_index": ev_idx,
                            "section": str(ev.get("section") or ""),
                            **ev_loc,
                            "match_status": ev_loc.get("match_status") or "not_found",
                            "highlight_mode": ev_loc.get("highlight_mode") or "line",
                            "matched_text": ev_loc.get("matched_text")
                            or ev_loc.get("text")
                            or "",
                            "value_rects": ev_loc.get("value_rects") or [],
                            "multi_page": bool(ev_loc.get("multi_page")),
                            "split_across_cells": bool(
                                ev_loc.get("split_across_cells")
                            ),
                        }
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
                    "evidence_locations": evidence_locations,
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
