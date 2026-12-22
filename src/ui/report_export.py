"""Self-contained HTML and PDF audit report export."""

from __future__ import annotations

import base64
import html
import io
import json
import math
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import pymupdf

from ui import documents

EXPORT_VERSION = 2
DEFAULT_MAX_IMAGE_BYTES = 15 * 1024 * 1024
DPI_LADDER = (150, 120, 96)

_REPORT_UNAVAILABLE_REASON = (
    "Current Report document pages are unavailable for this run (no converted PDF "
    "stored). All audit findings are listed in the register above."
)

_SUPPORT_UNAVAILABLE_REASON = (
    "Supporting Document pages are unavailable for this run (no converted PDF "
    "stored). All audit findings are listed in the register above."
)

_SOURCE_LABELS = {
    "report_final": "Current report",
    "supporting_doc": "Supporting document",
    "proposal": "Proposal (reference)",
    "history": "Previous report",
    "other": "Other",
}

_SOURCE_COUNT_KEYS = (
    "report_located",
    "report_unlocated",
    "supporting_doc",
    "proposal",
    "history",
    "other",
)

_PDF_SEVERITY_COLORS = {
    "error": (0.702, 0.149, 0.118),
    "warning": (0.541, 0.353, 0.0),
    "info": (0.067, 0.102, 0.149),
}

_A4_WIDTH = 595.28
_A4_HEIGHT = 841.89


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _text_or_dash(value: Any) -> str:
    if value is None:
        return "—"
    text = str(value).strip()
    return text or "—"


def _value_or_en_dash(value: Any) -> str:
    if value is None:
        return "–"
    text = str(value).strip()
    return text or "–"


def _safe_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _natural_check_key(check: Any) -> tuple[tuple[int, Any], ...]:
    text = str(check or "—").strip()
    parts = re.split(r"(\d+)", text)
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.upper())
        for part in parts
    )


def _format_created_at(value: Any) -> str:
    if value is None or value == "":
        return ""
    dt: Optional[datetime] = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except Exception:
            return ""
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
            try:
                dt = datetime.fromtimestamp(float(text), tz=timezone.utc)
            except Exception:
                dt = None
        if dt is None:
            iso_text = text
            if iso_text.endswith("Z"):
                iso_text = iso_text[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(iso_text)
            except Exception:
                return text
    if dt is None:
        return ""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def _clean_rects(raw_rects: Any) -> list[list[float]]:
    out: list[list[float]] = []
    if not isinstance(raw_rects, (list, tuple)):
        return out
    for raw in raw_rects:
        if not isinstance(raw, (list, tuple)) or len(raw) < 4:
            continue
        try:
            vals = [float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3])]
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in vals):
            continue
        x0 = max(0.0, min(1.0, vals[0]))
        y0 = max(0.0, min(1.0, vals[1]))
        x1 = max(0.0, min(1.0, vals[2]))
        y1 = max(0.0, min(1.0, vals[3]))
        if x1 > x0 and y1 > y0:
            out.append([x0, y0, x1, y1])
    return out


def _rects_overlap(ra: list[float], rb: list[float]) -> bool:
    return (
        min(ra[2], rb[2]) - max(ra[0], rb[0]) > 0.002
        and min(ra[3], rb[3]) - max(ra[1], rb[1]) > 0.002
    )


def _mode_token(value: Any) -> str:
    token = re.sub(r"[^A-Za-z0-9_-]+", "-", str(value or "line")).strip("-")
    return token or "line"


def _strip_markdown_inline(text: str) -> str:
    out = re.sub(r"\*\*(.+?)\*\*", r"\1", str(text or ""))
    out = re.sub(r"`([^`]+)`", r"\1", out)
    return out


# ---------------------------------------------------------------------------
# Public: filename + model
# ---------------------------------------------------------------------------

def safe_export_filename(report_id: str | None, run_id: str, ext: str) -> str:
    raw = (report_id or "").strip() or (run_id or "").strip() or "a6_run"
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", raw)
    stem = re.sub(r"_+", "_", stem)
    stem = stem.strip("._-")
    if not stem:
        stem = "a6_run"
    stem = stem[:80]
    return f"{stem}_audit_report.{ext.lstrip('.').lower()}"


def _prepare_role_pdf(
    run_dir: Path,
    entries: list[dict[str, Any]],
    role: str,
    unavailable_reason: str,
) -> tuple[bool, str, bool, Optional[Path], int, str, Optional[dict[str, Any]]]:
    role_entries = [
        entry
        for entry in entries
        if isinstance(entry, dict) and entry.get("role") == role
    ]
    if not role_entries:
        return False, "", False, None, 0, unavailable_reason, None

    def _entry_index(entry: dict[str, Any]) -> int:
        try:
            return int(entry.get("index") or 1)
        except (TypeError, ValueError):
            return 1

    target_entry = next(
        (e for e in role_entries if _entry_index(e) == 1),
        role_entries[0],
    )
    filename = str(target_entry.get("filename") or "")
    doc_index = _entry_index(target_entry)

    try:
        prep_candidate = documents.prepare_document(run_dir, role, doc_index)
        if not isinstance(prep_candidate, dict):
            raise ValueError("prepared document data is invalid")
        pdf_rel = prep_candidate.get("pdf") or target_entry.get("pdf")
        if not pdf_rel:
            fresh_entry = documents.get_document(run_dir, role, doc_index)
            if isinstance(fresh_entry, dict):
                pdf_rel = fresh_entry.get("pdf")
        if not pdf_rel:
            raise FileNotFoundError(f"converted {role} PDF is not recorded")
        pdf_path = run_dir / str(pdf_rel)
        if not pdf_path.exists():
            raise FileNotFoundError(str(pdf_path))
        try:
            with pymupdf.open(str(pdf_path)) as pdf_doc:
                page_count = int(pdf_doc.page_count or 0)
        except Exception:
            try:
                page_count = int(prep_candidate.get("pages") or 0)
            except (TypeError, ValueError):
                page_count = 0
        return True, filename, True, pdf_path, page_count, "", prep_candidate
    except Exception:
        return True, filename, False, None, 0, unavailable_reason, None


def _index_prep_findings(prep: Optional[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    by_index: dict[int, dict[str, Any]] = {}
    if isinstance(prep, dict):
        raw_prep_findings = prep.get("findings")
        if isinstance(raw_prep_findings, list):
            for loc_item in raw_prep_findings:
                if not isinstance(loc_item, dict):
                    continue
                try:
                    fi = int(loc_item.get("finding_index"))
                except (TypeError, ValueError):
                    continue
                by_index.setdefault(fi, loc_item)
    return by_index


def _collect_role_occurrences(
    finding: dict[str, Any],
    loc: Optional[dict[str, Any]],
    *,
    doc_role: str,
    doc_label: str,
    page_count: int,
    id_prefix: str,
) -> list[dict[str, Any]]:
    occurrences: list[dict[str, Any]] = []
    if not isinstance(loc, dict):
        return occurrences

    def _make(
        source: dict[str, Any],
        root_loc: dict[str, Any],
        page: int,
        rects: list[list[float]],
    ) -> dict[str, Any]:
        occ_idx = len(occurrences)
        return {
            "occ_id": f"{id_prefix}-p{page}-{occ_idx}",
            "doc_role": doc_role,
            "doc_label": doc_label,
            "rects": rects,
            "value_rects": _clean_rects(source.get("value_rects")),
            "page": page,
            "highlight_mode": str(
                source.get("highlight_mode") or root_loc.get("highlight_mode") or "line"
            ),
            "match_status": str(
                source.get("match_status") or root_loc.get("match_status") or "exact"
            ),
            "section": str(
                source.get("section") or finding["section"]
            ).strip() or "—",
            "matched_text": str(source.get("matched_text") or "").strip(),
            "badge_id": finding["badge_id"],
            "check": finding["check"],
            "severity": finding["severity"],
            "severity_rank": finding["severity_rank"],
            "seq": finding["seq"],
            "finding_index": finding["finding_index"],
        }

    raw_ev_locs = loc.get("evidence_locations")
    if isinstance(raw_ev_locs, list) and raw_ev_locs:
        for ev_loc in raw_ev_locs:
            if not isinstance(ev_loc, dict):
                continue
            page = ev_loc.get("page")
            if not isinstance(page, int) or isinstance(page, bool) or page < 1:
                continue
            if page_count and page > page_count:
                continue
            rects = _clean_rects(ev_loc.get("rects"))
            if not rects:
                continue
            occurrences.append(_make(ev_loc, loc, page, rects))

    if not occurrences:
        page = loc.get("page")
        if (
            isinstance(page, int)
            and not isinstance(page, bool)
            and page >= 1
            and (not page_count or page <= page_count)
        ):
            rects = _clean_rects(loc.get("rects"))
            if rects:
                occurrences.append(_make(loc, loc, page, rects))

    return occurrences


def _format_finding_page_ref(finding: dict[str, Any]) -> str:
    rep_occs = finding.get("report_occurrences") or []
    sup_occs = finding.get("support_occurrences") or []
    parts: list[str] = []
    if rep_occs:
        parts.append(f"p. {int(rep_occs[0]['page'])}")
    if sup_occs:
        parts.append(f"Sup p. {int(sup_occs[0]['page'])}")
    if parts:
        return " / ".join(parts)
    page = finding.get("primary_page")
    if isinstance(page, int):
        prefix = "Sup p." if finding.get("primary_doc_role") == "supporting_doc" else "p."
        return f"{prefix} {page}"
    return "p. —"


def _format_pdf_link_token(finding: dict[str, Any]) -> str:
    page = int(finding["primary_page"])
    if finding.get("primary_doc_role") == "supporting_doc":
        return f"[{finding['badge_id']} → Sup p.{page}]"
    return f"[{finding['badge_id']} → p.{page}]"


def _build_recon_items(model: dict[str, Any]) -> list[str]:
    findings = model["findings"]
    counts = model["source_counts"]
    support_located = int(model.get("support_located_count") or 0)
    items = [
        f"Total findings: {len(findings)}",
        f"Current report located: {counts['report_located']}",
        f"Current report unlocated: {counts['report_unlocated']}",
    ]
    for label, key in (
        ("Supporting document", "supporting_doc"),
        ("Proposal (reference)", "proposal"),
        ("Previous report", "history"),
        ("Other", "other"),
    ):
        val = counts.get(key)
        if key == "supporting_doc" and val:
            if support_located:
                items.append(f"{label}: {val} ({support_located} located)")
            else:
                items.append(f"{label}: {val}")
        elif key == "supporting_doc" and support_located:
            items.append(f"Supporting doc located: {support_located}")
        elif val:
            items.append(f"{label}: {val}")
    return items


def _build_other_empty_note(model: dict[str, Any]) -> str:
    total = len(model["findings"])
    if not total:
        return "No findings recorded for this run."
    if model.get("support_pdf_available"):
        return (
            f"All {total} findings are located on the Current Report or "
            "Supporting Document pages below."
        )
    return (
        f"All {total} findings are located on the Current Report pages below."
    )


def build_export_model(run_dir: Path, run_info: dict[str, Any]) -> dict[str, Any]:
    run_dir = Path(run_dir)
    run_info = run_info if isinstance(run_info, dict) else {}
    final_path = run_dir / "final.json"
    if not final_path.exists():
        raise ValueError("final.json is missing")
    try:
        final = json.loads(final_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"final.json is not valid JSON: {exc}") from exc
    if not isinstance(final, dict):
        raise ValueError("final.json must contain a JSON object")
    if not isinstance(final.get("findings"), list):
        raise ValueError("final.json must contain a findings list")

    # ------------------------------------------------------------------
    # Current report & supporting document prep
    # ------------------------------------------------------------------
    try:
        entries = documents.list_documents(run_dir)
    except Exception:
        entries = []

    (
        _report_present,
        report_filename,
        report_pdf_available,
        report_pdf_path,
        report_page_count,
        report_unavailable_reason,
        prep,
    ) = _prepare_role_pdf(
        run_dir, entries, "report_final", _REPORT_UNAVAILABLE_REASON
    )

    (
        support_present,
        support_filename,
        support_pdf_available,
        support_pdf_path,
        support_page_count,
        support_unavailable_reason,
        support_prep,
    ) = _prepare_role_pdf(
        run_dir, entries, "supporting_doc", _SUPPORT_UNAVAILABLE_REASON
    )

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------
    run_id = str(run_info.get("run_id") or run_dir.name)
    report_id = str(final.get("report_id") or run_id)
    request_uuid = str(run_info.get("request_uuid") or "")
    try:
        attempt = max(1, int(run_info.get("attempt") or 1))
    except (TypeError, ValueError):
        attempt = 1
    created_at_iso = _format_created_at(run_info.get("created_at"))
    overall = _safe_dict(final.get("overall"))
    verdict_status = str(overall.get("status") or "").strip()

    # ------------------------------------------------------------------
    # Assessment Summary
    # ------------------------------------------------------------------
    iso_markdown = ""
    data_obj = _safe_dict(final.get("data"))
    for candidate in (
        _safe_dict(data_obj.get("iso_output")).get("value"),
        _safe_dict(final.get("iso_output")).get("value"),
        _safe_dict(final.get("summary")).get("plain_language"),
    ):
        if candidate is not None and str(candidate).strip():
            iso_markdown = str(candidate)
            break

    raw_summary_lines = final.get("summary_lines")
    summary_lines: list[str] = []
    if isinstance(raw_summary_lines, list):
        summary_lines = [
            str(line).strip()
            for line in raw_summary_lines
            if str(line).strip()
        ]

    kpis: list[dict[str, str]] = []
    raw_kpis = final.get("kpi_results")
    if isinstance(raw_kpis, list):
        for item in raw_kpis:
            if not isinstance(item, dict):
                continue
            kpis.append(
                {
                    "kpi_id": _text_or_dash(item.get("kpi_id")),
                    "label": _text_or_dash(item.get("label")),
                    "target": _value_or_en_dash(item.get("target")),
                    "actual": _value_or_en_dash(item.get("actual")),
                    "achievement": _text_or_dash(item.get("achievement")),
                }
            )

    milestones: list[dict[str, str]] = []
    raw_milestones = final.get("milestone_results")
    if isinstance(raw_milestones, list):
        for item in raw_milestones:
            if not isinstance(item, dict):
                continue
            result = item.get("result") or item.get("status") or "—"
            milestones.append(
                {
                    "milestone_no": _text_or_dash(item.get("milestone_no")),
                    "activity": _text_or_dash(item.get("activity")),
                    "result": _text_or_dash(result),
                }
            )

    not_verified: list[str] = []
    raw_not_verified = _safe_dict(final.get("coverage")).get("not_verified")
    if isinstance(raw_not_verified, list):
        not_verified = [
            str(item).strip()
            for item in raw_not_verified
            if str(item).strip()
        ]

    # ------------------------------------------------------------------
    # Canonical finding ordering & normalization
    # ------------------------------------------------------------------
    def _sort_tuple(item: tuple[int, dict[str, Any]]) -> tuple[Any, ...]:
        idx, finding = item
        sev_low = str(finding.get("severity") or "").strip().lower()
        rank = 0 if sev_low == "error" else 1 if sev_low == "warning" else 2
        return (rank, _natural_check_key(finding.get("check")), idx)

    raw_findings = [
        (idx, finding)
        for idx, finding in enumerate(final.get("findings") or [])
        if isinstance(finding, dict)
    ]
    ordered_findings = sorted(raw_findings, key=_sort_tuple)

    prep_by_index = _index_prep_findings(prep)
    support_prep_by_index = _index_prep_findings(support_prep)

    source_counts = {key: 0 for key in _SOURCE_COUNT_KEYS}
    canonical_findings: list[dict[str, Any]] = []

    for seq, (original_idx, raw_f) in enumerate(ordered_findings, 1):
        sev_low = str(raw_f.get("severity") or "").strip().lower()
        if sev_low == "error":
            severity, severity_rank = "error", 0
        elif sev_low == "warning":
            severity, severity_rank = "warning", 1
        else:
            severity, severity_rank = "info", 2

        action_a = str(raw_f.get("action") or "").strip()
        action_b = str(raw_f.get("corrective_action") or "").strip()
        if action_a and action_b and action_a != action_b:
            action = action_a + "\n" + action_b
        else:
            action = action_a or action_b or "—"

        raw_evidence = raw_f.get("evidence")
        ev_list = (
            [ev for ev in raw_evidence if isinstance(ev, dict)]
            if isinstance(raw_evidence, list)
            else []
        )
        ev0 = ev_list[0] if ev_list else {}
        raw_role = (
            documents.evidence_role(ev0.get("file"))
            if ev0.get("file")
            else "other"
        )
        primary_role = (
            raw_role
            if raw_role in {"report_final", "supporting_doc", "proposal", "history"}
            else "other"
        )
        source_label = _SOURCE_LABELS.get(primary_role, _SOURCE_LABELS["other"])
        section = str(
            ev0.get("section")
            or raw_f.get("subject")
            or raw_f.get("kpi_id")
            or "—"
        ).strip() or "—"
        quote = str(
            raw_f.get("quote") or raw_f.get("comparison_quote") or ""
        ).strip()
        badge_id = f"#{seq:02d}"

        finding: dict[str, Any] = {
            "finding_index": original_idx,
            "seq": seq,
            "badge_id": badge_id,
            "check": str(raw_f.get("check") or "—").strip() or "—",
            "severity": severity,
            "severity_rank": severity_rank,
            "failed_reason": str(raw_f.get("message") or "").strip() or "—",
            "expected": str(raw_f.get("expected") or "").strip() or "—",
            "found": str(raw_f.get("found") or "").strip() or "—",
            "action": action,
            "quote": quote,
            "section": section,
            "primary_role": primary_role,
            "source_label": source_label,
        }

        raw_report_occs = (
            _collect_role_occurrences(
                finding,
                prep_by_index.get(original_idx),
                doc_role="report_final",
                doc_label=_SOURCE_LABELS["report_final"],
                page_count=report_page_count,
                id_prefix=f"f{seq:02d}",
            )
            if report_pdf_available
            else []
        )
        raw_support_occs = (
            _collect_role_occurrences(
                finding,
                support_prep_by_index.get(original_idx),
                doc_role="supporting_doc",
                doc_label=_SOURCE_LABELS["supporting_doc"],
                page_count=support_page_count,
                id_prefix=f"f{seq:02d}-sup",
            )
            if support_pdf_available
            else []
        )

        is_located_on_report = bool(report_pdf_available and raw_report_occs)
        is_located_on_support = bool(support_pdf_available and raw_support_occs)
        is_located = is_located_on_report or is_located_on_support

        finding["report_occurrences"] = raw_report_occs if is_located_on_report else []
        finding["support_occurrences"] = raw_support_occs if is_located_on_support else []
        finding["occurrences"] = (
            finding["report_occurrences"] + finding["support_occurrences"]
        )
        if is_located_on_report:
            finding["primary_doc_role"] = "report_final"
            finding["primary_page"] = finding["report_occurrences"][0]["page"]
        elif is_located_on_support:
            finding["primary_doc_role"] = "supporting_doc"
            finding["primary_page"] = finding["support_occurrences"][0]["page"]
        else:
            finding["primary_doc_role"] = primary_role
            finding["primary_page"] = None
        finding["is_located_on_report"] = is_located_on_report
        finding["is_located_on_support"] = is_located_on_support
        finding["is_located"] = is_located

        if is_located_on_report:
            bucket = "report_located"
        elif primary_role == "report_final":
            bucket = "report_unlocated"
        elif primary_role in ("supporting_doc", "proposal", "history"):
            bucket = primary_role
        else:
            bucket = "other"
        finding["source_bucket"] = bucket
        source_counts[bucket] += 1
        canonical_findings.append(finding)

    error_count = sum(
        1 for f in canonical_findings if f["severity"] == "error"
    )
    warning_count = sum(
        1 for f in canonical_findings if f["severity"] == "warning"
    )
    support_located_count = sum(
        1 for f in canonical_findings if f["is_located_on_support"]
    )
    located_findings = [
        f for f in canonical_findings if f["is_located"]
    ]
    other_or_unlocated_findings = [
        f for f in canonical_findings if not f["is_located"]
    ]

    # ------------------------------------------------------------------
    # Overlap clustering & pointer z-index per (doc_role, page)
    # ------------------------------------------------------------------
    page_occurrences: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for finding in located_findings:
        for occ in finding["occurrences"]:
            page_occurrences.setdefault(
                (occ["doc_role"], occ["page"]), []
            ).append(occ)

    finding_by_badge = {f["badge_id"]: f for f in canonical_findings}
    sort_key_by_badge = {
        f["badge_id"]: (
            f["severity_rank"],
            _natural_check_key(f["check"]),
            f["seq"],
        )
        for f in canonical_findings
    }

    for occs in page_occurrences.values():
        def _bbox_area(occ: dict[str, Any]) -> float:
            rects = occ["rects"]
            bx0 = min(r[0] for r in rects)
            by0 = min(r[1] for r in rects)
            bx1 = max(r[2] for r in rects)
            by1 = max(r[3] for r in rects)
            return max(1e-6, (bx1 - bx0) * (by1 - by0))

        ordered_occs = sorted(
            occs,
            key=lambda occ: (
                -_bbox_area(occ),
                -occ["severity_rank"],
                occ["seq"],
            ),
        )
        for rank, occ in enumerate(ordered_occs):
            occ["z_index"] = 20 + rank

        for occ in occs:
            badge_ids = {occ["badge_id"]}
            for other in occs:
                if other is occ:
                    continue
                overlaps = any(
                    _rects_overlap(ra, rb)
                    for ra in occ["rects"]
                    for rb in other["rects"]
                )
                if overlaps:
                    badge_ids.add(other["badge_id"])
            occ["overlap_badge_ids"] = sorted(
                badge_ids,
                key=lambda bid: (
                    finding_by_badge[bid]["severity_rank"],
                    sort_key_by_badge[bid],
                ),
            )

    return {
        "export_version": EXPORT_VERSION,
        "run_id": run_id,
        "report_id": report_id,
        "request_uuid": request_uuid,
        "attempt": attempt,
        "created_at_iso": created_at_iso,
        "report_filename": report_filename,
        "verdict_status": verdict_status,
        "report_pdf_available": report_pdf_available,
        "report_pdf_path": report_pdf_path,
        "report_page_count": report_page_count,
        "report_unavailable_reason": report_unavailable_reason,
        "support_present": support_present,
        "support_filename": support_filename,
        "support_pdf_available": support_pdf_available,
        "support_pdf_path": support_pdf_path,
        "support_page_count": support_page_count,
        "support_unavailable_reason": support_unavailable_reason,
        "support_located_count": support_located_count,
        "iso_markdown": iso_markdown,
        "summary_lines": summary_lines,
        "kpis": kpis,
        "milestones": milestones,
        "not_verified": not_verified,
        "findings": canonical_findings,
        "located_findings": located_findings,
        "other_or_unlocated_findings": other_or_unlocated_findings,
        "source_counts": source_counts,
        "error_count": error_count,
        "warning_count": warning_count,
        "total_findings": len(canonical_findings),
    }


# ---------------------------------------------------------------------------
# HTML helpers
# ---------------------------------------------------------------------------

def _md_inline(text: str) -> str:
    escaped = html.escape(str(text or ""), quote=True)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    return escaped


def _render_safe_markdown(markdown: str) -> str:
    out: list[str] = []
    in_list = False

    def close_list() -> None:
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    for raw_line in str(markdown or "").splitlines():
        line = raw_line.strip()
        if not line:
            close_list()
            continue
        if re.fullmatch(r"-{3,}", line):
            close_list()
            out.append("<hr>")
            continue
        if line.startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_md_inline(line[2:])}</li>")
            continue
        close_list()
        if re.fullmatch(r"\*\*.+\*\*", line) and len(line) > 4:
            out.append(f"<h4>{_md_inline(line[2:-2])}</h4>")
            continue
        out.append(f"<p>{_md_inline(line)}</p>")
    close_list()
    return "\n".join(out)


def _render_iso_summary_html(model: dict[str, Any]) -> str:
    iso = str(model.get("iso_markdown") or "")
    if iso.strip():
        return _render_safe_markdown(iso)
    summary_lines = model.get("summary_lines") or []
    if summary_lines:
        items = "".join(f"<li>{_esc(line)}</li>" for line in summary_lines)
        return f'<ul class="plain-list">{items}</ul>'
    return '<p class="muted">No ISO summary in this output.</p>'


def _severity_pill(severity: str) -> str:
    sev = severity if severity in ("error", "warning", "info") else "info"
    return f'<span class="sev-pill sev-{sev}">{_esc(sev.upper())}</span>'


def _render_findings_table(
    findings: list[dict[str, Any]],
    *,
    source_column: bool,
) -> str:
    if source_column:
        headers = [
            "#",
            "Check",
            "Severity",
            "Source & Section",
            "Failed reason",
            "Expected",
            "Found",
            "Action",
        ]
    else:
        headers = [
            "#",
            "Check",
            "Severity",
            "Page & Section",
            "Failed reason",
            "Expected",
            "Found",
            "Action",
        ]
    head_html = "".join(f'<th scope="col">{h}</th>' for h in headers)
    rows_html: list[str] = []
    for finding in findings:
        if source_column:
            source_section = (
                f'{finding["source_label"]} · {finding["section"]}'
            )
        else:
            page_text = _format_finding_page_ref(finding)
            occurrences = finding.get("occurrences") or []
            occ_section = (
                occurrences[0].get("section") if occurrences else finding["section"]
            )
            source_section = f"{page_text} · {occ_section or finding['section']}"
        rows_html.append(
            "<tr>"
            f'<td class="col-badge"><span class="badge-id">{_esc(finding["badge_id"])}</span></td>'
            f'<td class="col-check mono">{_esc(finding["check"])}</td>'
            f'<td class="col-sev">{_severity_pill(finding["severity"])}</td>'
            f'<td class="col-loc">{_esc(source_section)}</td>'
            f'<td class="cell-pre">{_esc(finding["failed_reason"])}</td>'
            f'<td class="cell-pre">{_esc(finding["expected"])}</td>'
            f'<td class="cell-pre">{_esc(finding["found"])}</td>'
            f'<td class="cell-pre">{_esc(finding["action"])}</td>'
            "</tr>"
        )
    if not rows_html:
        rows_html.append(
            '<tr><td colspan="8" class="muted">No findings in this section.</td></tr>'
        )
    return (
        '<div class="table-scroll"><table class="findings-table">'
        f"<thead><tr>{head_html}</tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody>"
        "</table></div>"
    )


def _render_html_page_image(page: dict[str, Any], alt_prefix: str = "Current report") -> str:
    return (
        f'<img class="report-page-img" src="data:{_esc(page["mime"])};base64,'
        f'{_esc(page["data_b64"])}" alt="{_esc(alt_prefix)} page {int(page["page_num"])}" '
        f'width="{int(page["width_px"])}" height="{int(page["height_px"])}"/>'
    )


def _render_doc_pages_html(
    pages_meta: list[dict[str, Any]],
    page_occ_map: dict[int, list[tuple[dict[str, Any], dict[str, Any]]]],
    *,
    id_prefix: str,
    heading_prefix: str,
    alt_prefix: str,
) -> list[str]:
    parts: list[str] = []
    total_pages = len(pages_meta)
    for page in pages_meta:
        page_num = int(page["page_num"])
        page_occs = page_occ_map.get(page_num, [])
        seen_badges: set[str] = set()
        badges_html: list[str] = []
        for _finding, occ in page_occs:
            badge = occ["badge_id"]
            if badge in seen_badges:
                continue
            seen_badges.add(badge)
            badges_html.append(
                f'<span class="page-badge-pill sev-{_esc(occ["severity"])}">'
                f'{_esc(badge)} {_esc(occ["check"])}</span>'
            )
        hits_html: list[str] = []
        values_html: list[str] = []
        for _finding, occ in page_occs:
            sev = occ["severity"]
            occ_id = occ["occ_id"]
            badge = occ["badge_id"]
            check = occ["check"]
            overlap_str = ",".join(occ.get("overlap_badge_ids") or [badge])
            mode = _mode_token(occ.get("highlight_mode"))
            doc_label = occ.get("doc_label") or alt_prefix
            rects = occ.get("rects") or []
            for ri, rect in enumerate(rects):
                x0, y0, x1, y1 = rect
                id_attr = f' id="occ-{_esc(occ_id)}"' if ri == 0 else ""
                style = (
                    f"left:{x0 * 100:.4f}%;top:{y0 * 100:.4f}%;"
                    f"width:{max(0.2, (x1 - x0) * 100):.4f}%;"
                    f"height:{max(0.2, (y1 - y0) * 100):.4f}%;"
                    f"z-index:{int(occ.get('z_index', 20))};"
                )
                aria_label = (
                    f"{badge} {check} — {sev} — {doc_label} page {page_num} — "
                    f"{occ.get('section') or '—'}"
                )
                inner = (
                    f'<span class="hl-badge{" badge-inside" if y0 < 0.025 else ""}" aria-hidden="true">'
                    f"{_esc(badge)} {_esc(check)}</span>"
                    if ri == 0
                    else ""
                )
                hits_html.append(
                    f'<button type="button" '
                    f'class="hl-hit sev-{_esc(sev)} mode-{_esc(mode)}"{id_attr} '
                    f'data-badge="{_esc(badge)}" data-occ="{_esc(occ_id)}" '
                    f'data-overlaps="{_esc(overlap_str)}" style="{style}" '
                    f'aria-label="{_esc(aria_label)}" aria-haspopup="dialog" '
                    f'aria-expanded="false">{inner}</button>'
                )
            for vrect in occ.get("value_rects") or []:
                vx0, vy0, vx1, vy1 = vrect
                vstyle = (
                    f"left:{vx0 * 100:.4f}%;top:{vy0 * 100:.4f}%;"
                    f"width:{max(0.2, (vx1 - vx0) * 100):.4f}%;"
                    f"height:{max(0.2, (vy1 - vy0) * 100):.4f}%;"
                )
                values_html.append(
                    f'<span class="hl-value sev-{_esc(sev)}" '
                    f'style="{vstyle}" aria-hidden="true"></span>'
                )
        parts.append(
            f'<article class="report-page-card" id="{_esc(id_prefix)}{page_num}">'
            '<div class="report-page-head">'
            f'<span class="page-no">{_esc(heading_prefix)} {page_num} / {total_pages}</span>'
            f'<div class="page-badges">{"".join(badges_html)}</div>'
            "</div>"
            f'<div class="report-page-stage" style="aspect-ratio: '
            f'{float(page["width_pt"]):.4f} / {float(page["height_pt"]):.4f};">'
            f"{_render_html_page_image(page, alt_prefix)}"
            '<div class="report-overlay-layer">'
            f'{"".join(hits_html)}{"".join(values_html)}'
            "</div>"
            "</div>"
            "</article>"
        )
    return parts


def _render_pdf_pages_for_dpi(pdf_path: Path, dpi: int) -> tuple[list[dict[str, Any]], int]:
    rendered: list[dict[str, Any]] = []
    running_total = 0
    with pymupdf.open(str(pdf_path)) as pdf_doc:
        for page_num, page in enumerate(pdf_doc, 1):
            pix = page.get_pixmap(dpi=dpi, alpha=False)
            if bool(page.get_images(full=True)):
                image_bytes = pix.tobytes("jpeg", jpg_quality=86)
                mime = "image/jpeg"
            else:
                image_bytes = pix.tobytes("png")
                mime = "image/png"
            rendered.append(
                {
                    "page_num": page_num,
                    "width_pt": float(page.rect.width),
                    "height_pt": float(page.rect.height),
                    "width_px": int(pix.width),
                    "height_px": int(pix.height),
                    "mime": mime,
                    "data_b64": base64.b64encode(image_bytes).decode("ascii"),
                    "raw_bytes_len": len(image_bytes),
                }
            )
            running_total += len(image_bytes)
    return rendered, running_total


# ---------------------------------------------------------------------------
# Public: HTML export
# ---------------------------------------------------------------------------

def render_html_report(
    run_dir: Path,
    run_info: dict[str, Any],
    *,
    max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
) -> bytes:
    model = build_export_model(run_dir, run_info)

    has_report_pdf = bool(model["report_pdf_available"] and model.get("report_pdf_path"))
    has_support_pdf = bool(model["support_pdf_available"] and model.get("support_pdf_path"))

    pages_meta: list[dict[str, Any]] = []
    support_pages_meta: list[dict[str, Any]] = []
    chosen_dpi = DPI_LADDER[0]
    total_bytes = 0
    if has_report_pdf or has_support_pdf:
        for dpi in DPI_LADDER:
            rep_rendered: list[dict[str, Any]] = []
            sup_rendered: list[dict[str, Any]] = []
            running_total = 0
            if has_report_pdf:
                rep_rendered, rep_bytes = _render_pdf_pages_for_dpi(
                    Path(model["report_pdf_path"]), dpi
                )
                running_total += rep_bytes
            if has_support_pdf:
                sup_rendered, sup_bytes = _render_pdf_pages_for_dpi(
                    Path(model["support_pdf_path"]), dpi
                )
                running_total += sup_bytes
            chosen_dpi = dpi
            pages_meta = rep_rendered
            support_pages_meta = sup_rendered
            total_bytes = running_total
            if total_bytes <= max_image_bytes or dpi == DPI_LADDER[-1]:
                break

    dpi_notice = ""
    if (has_report_pdf or has_support_pdf) and (
        chosen_dpi < 150 or total_bytes > max_image_bytes
    ):
        if chosen_dpi < 150:
            dpi_notice = (
                f"Page renders stepped down from 150 DPI to {chosen_dpi} DPI "
                f"({total_bytes / (1024 * 1024):.2f} MB raw images) to stay within "
                f"the {max_image_bytes / (1024 * 1024):.2f} MB offline report budget."
            )
        else:
            dpi_notice = (
                f"Rendered at {chosen_dpi} DPI "
                f"({total_bytes / (1024 * 1024):.2f} MB raw images), exceeding the "
                f"{max_image_bytes / (1024 * 1024):.2f} MB offline budget."
            )

    findings = model["findings"]
    located = model["located_findings"]
    other = model["other_or_unlocated_findings"]

    reconciliation_html = "".join(
        f'<span class="recon-item">{_esc(item)}</span>'
        for item in _build_recon_items(model)
    )

    kpi_table = ""
    if model["kpis"]:
        kpi_rows = "".join(
            "<tr>"
            f'<td><span class="mono">{_esc(k["kpi_id"])}</span> {_esc(k["label"])}</td>'
            f'<td class="num tabular">{_esc(k["target"])} → {_esc(k["actual"])}</td>'
            f'<td>{_esc(k["achievement"])}</td>'
            "</tr>"
            for k in model["kpis"]
        )
        kpi_table = (
            '<table class="summary-table kpi-table">'
            "<thead><tr><th>KPI</th><th>Target → Actual</th><th>Achievement</th></tr></thead>"
            f"<tbody>{kpi_rows}</tbody></table>"
        )
    else:
        kpi_table = '<p class="muted">No KPI data.</p>'

    milestone_table = ""
    if model["milestones"]:
        milestone_rows = "".join(
            "<tr>"
            f'<td class="mono">#{_esc(m["milestone_no"])}</td>'
            f'<td>{_esc(m["activity"])}</td>'
            f'<td>{_esc(m["result"])}</td>'
            "</tr>"
            for m in model["milestones"]
        )
        milestone_table = (
            '<table class="summary-table milestone-table">'
            "<thead><tr><th>#</th><th>Activity</th><th>Result</th></tr></thead>"
            f"<tbody>{milestone_rows}</tbody></table>"
        )
    else:
        milestone_table = '<p class="muted">No milestone data.</p>'

    if model["not_verified"]:
        not_verified_html = (
            '<ul class="plain-list not-verified-list">'
            + "".join(
                f"<li>{_esc(item)}</li>" for item in model["not_verified"]
            )
            + "</ul>"
        )
    else:
        not_verified_html = '<p class="muted">None.</p>'

    jump_chip_parts: list[str] = []
    for f in located:
        if f.get("report_occurrences"):
            first_rep = f["report_occurrences"][0]
            jump_chip_parts.append(
                f'<a href="#occ-{_esc(first_rep["occ_id"])}" '
                f'class="jump-chip sev-{_esc(f["severity"])}" '
                f'data-jump-badge="{_esc(f["badge_id"])}" '
                f'data-jump-occ="{_esc(first_rep["occ_id"])}">'
                f'{_esc(f["badge_id"])} {_esc(f["check"])} · p. {int(first_rep["page"])}</a>'
            )
        if f.get("support_occurrences"):
            first_sup = f["support_occurrences"][0]
            jump_chip_parts.append(
                f'<a href="#occ-{_esc(first_sup["occ_id"])}" '
                f'class="jump-chip sev-{_esc(f["severity"])}" '
                f'data-jump-badge="{_esc(f["badge_id"])}" '
                f'data-jump-occ="{_esc(first_sup["occ_id"])}">'
                f'{_esc(f["badge_id"])} {_esc(f["check"])} · Sup p. {int(first_sup["page"])}</a>'
            )
    jump_chips = "".join(jump_chip_parts)
    jump_strip_html = (
        f'<nav class="jump-strip" aria-label="Quick jump to findings">{jump_chips}</nav>'
        if jump_chips
        else ""
    )

    schedule_table = _render_findings_table(located, source_column=False)
    schedule_html = (
        '<details class="findings-schedule">'
        f"<summary>Findings reference schedule ({len(located)} located)</summary>"
        f'<div class="findings-schedule-body">{schedule_table}</div>'
        "</details>"
    )

    if other:
        other_section_html = _render_findings_table(other, source_column=True)
    else:
        other_section_html = f'<p class="all-located-note">{_esc(_build_other_empty_note(model))}</p>'

    report_occ_map: dict[int, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    support_occ_map: dict[int, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for finding in located:
        for occ in finding.get("report_occurrences") or []:
            report_occ_map.setdefault(occ["page"], []).append((finding, occ))
        for occ in finding.get("support_occurrences") or []:
            support_occ_map.setdefault(occ["page"], []).append((finding, occ))

    pages_html_parts = (
        _render_doc_pages_html(
            pages_meta,
            report_occ_map,
            id_prefix="page-",
            heading_prefix="Page",
            alt_prefix="Current report",
        )
        if has_report_pdf and pages_meta
        else []
    )

    pages_section_parts: list[str] = []
    if dpi_notice:
        pages_section_parts.append(
            f'<div class="dpi-notice" role="status">{_esc(dpi_notice)}</div>'
        )
    if not has_report_pdf or not pages_meta:
        reason = model.get("report_unavailable_reason") or _REPORT_UNAVAILABLE_REASON
        pages_section_parts.append(
            f'<div class="unavailable-notice">{_esc(reason)}</div>'
        )
    pages_section_parts.extend(pages_html_parts)

    support_section_html = ""
    if model.get("support_present"):
        support_section_parts: list[str] = []
        if not has_support_pdf or not support_pages_meta:
            sup_reason = (
                model.get("support_unavailable_reason") or _SUPPORT_UNAVAILABLE_REASON
            )
            support_section_parts.append(
                f'<div class="unavailable-notice">{_esc(sup_reason)}</div>'
            )
        else:
            support_section_parts.extend(
                _render_doc_pages_html(
                    support_pages_meta,
                    support_occ_map,
                    id_prefix="page-sup-",
                    heading_prefix="Supporting Doc · Page",
                    alt_prefix="Supporting document",
                )
            )
        support_section_html = (
            '\n  <section class="section-card" id="support-pages">'
            "\n    <h2>3. Supporting Document — Highlighted Pages</h2>"
            f'\n    {"".join(support_section_parts)}'
            "\n  </section>"
        )

    findings_map: dict[str, dict[str, Any]] = {}
    for finding in findings:
        findings_map[finding["badge_id"]] = {
            "badge_id": finding["badge_id"],
            "seq": finding["seq"],
            "check": finding["check"],
            "severity": finding["severity"],
            "severity_rank": finding["severity_rank"],
            "failed_reason": finding["failed_reason"],
            "expected": finding["expected"],
            "found": finding["found"],
            "action": finding["action"],
            "quote": finding["quote"],
            "section": finding["section"],
            "source_label": finding["source_label"],
            "primary_role": finding["primary_role"],
            "source_bucket": finding["source_bucket"],
            "is_located_on_report": finding["is_located_on_report"],
            "is_located_on_support": finding["is_located_on_support"],
            "primary_page": finding["primary_page"],
            "occurrences": [
                {
                    "occ_id": occ["occ_id"],
                    "doc_role": occ["doc_role"],
                    "doc_label": occ["doc_label"],
                    "page": occ["page"],
                    "section": occ["section"],
                    "badge_id": occ["badge_id"],
                    "matched_text": occ.get("matched_text", ""),
                }
                for occ in finding["occurrences"]
            ],
        }
    findings_json = json.dumps(findings_map, ensure_ascii=False).replace(
        "</", "<\\/"
    )

    verdict_html = (
        f'<span class="verdict-chip sev-error">Error {model["error_count"]}</span>'
        f'<span class="verdict-chip sev-warning">Warning {model["warning_count"]}</span>'
        f'<span class="verdict-chip sev-info">Total {len(findings)}</span>'
    )

    masthead_meta = [
        ("Report ID", model["report_id"]),
        ("Generated", model["created_at_iso"] or "—"),
        ("Request UUID", model["request_uuid"] or "—"),
        ("Attempt", str(model["attempt"])),
        ("Current Report", model["report_filename"] or "—"),
    ]
    if model.get("support_present"):
        masthead_meta.append(("Supporting Document", model["support_filename"] or "—"))
    masthead_meta.append(("Verdict", model["verdict_status"] or "—"))
    masthead_meta_html = "".join(
        f'<div class="meta-item"><span class="meta-label">{_esc(label)}</span>'
        f'<span class="meta-value">{_esc(value)}</span></div>'
        for label, value in masthead_meta
    )

    page_title = f'A6 Audit Report — {model["report_id"]}' if model["report_id"] else "A6 Audit Report"
    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(page_title)}</title>
<style>
:root {{
  --paper: #e9edf2;
  --sheet: #ffffff;
  --ink: #111a26;
  --ink-2: #5a6b7b;
  --rule: #c9d2dc;
  --rule-dark: #98a6b5;
  --signal: #b3261e;
  --signal-wash: #fbedeb;
  --caution: #8a5a00;
  --caution-wash: #fbf3e2;
  --pass: #1f6f5c;
  --ui: Bahnschrift, "Arial Narrow", "Segoe UI", system-ui, sans-serif;
  --serif: "Sitka Text", Cambria, Georgia, serif;
  --mono: Consolas, "Courier New", monospace;
}}
* {{ box-sizing: border-box; border-radius: 0; }}
html, body {{ margin: 0; padding: 0; }}
body {{
  background: var(--paper);
  color: var(--ink);
  font-family: var(--ui);
  font-size: 14px;
  line-height: 1.45;
  font-variant-numeric: tabular-nums;
}}
.sheet {{ max-width: 1180px; margin: 0 auto; padding: 24px; }}
.mono {{ font-family: var(--mono); font-variant-numeric: tabular-nums; }}
.muted {{ color: var(--ink-2); }}
.masthead {{
  background: var(--sheet);
  border: 1px solid var(--rule);
  border-top: 4px solid var(--ink);
  padding: 18px 20px;
}}
.kicker {{
  font-size: 11px;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: var(--ink-2);
  font-weight: 700;
}}
.masthead h1 {{
  margin: 4px 0 12px;
  font-size: 26px;
  line-height: 1.15;
  letter-spacing: -0.01em;
}}
.masthead-top {{ display: flex; flex-wrap: wrap; justify-content: space-between; gap: 12px; align-items: flex-start; }}
.verdict-chips {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.meta-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 8px 16px; border-top: 1px solid var(--rule); padding-top: 12px; }}
.meta-item {{ display: flex; flex-direction: column; gap: 1px; }}
.meta-label {{ font-size: 10px; letter-spacing: 0.08em; text-transform: uppercase; color: var(--ink-2); }}
.meta-value {{ font-family: var(--mono); font-size: 12px; overflow-wrap: anywhere; }}
.reconciliation {{
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 12px 0 18px;
  padding: 8px 10px;
  background: var(--sheet);
  border: 1px solid var(--rule);
  border-left: 3px solid var(--ink);
}}
.recon-item {{ font-family: var(--mono); font-size: 12px; padding: 2px 8px; border-right: 1px solid var(--rule); }}
.recon-item:last-child {{ border-right: 0; }}
.sev-error {{ --sev: var(--signal); --sev-wash: var(--signal-wash); }}
.sev-warning {{ --sev: var(--caution); --sev-wash: var(--caution-wash); }}
.sev-info {{ --sev: var(--ink); --sev-wash: var(--paper); }}
.sev-pill, .verdict-chip, .jump-chip, .page-badge-pill, .dialog-tab {{
  display: inline-block;
  border: 1px solid var(--sev, var(--rule-dark));
  background: var(--sev-wash, var(--sheet));
  color: var(--sev, var(--ink));
  font-size: 11px;
  font-weight: 700;
  padding: 2px 6px;
  text-decoration: none;
  white-space: nowrap;
}}
.verdict-chip {{ padding: 3px 8px; }}
.section-card {{
  background: var(--sheet);
  border: 1px solid var(--rule);
  padding: 16px 18px;
  margin-top: 16px;
}}
.section-card > h2 {{
  margin: 0 0 12px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--ink);
  font-size: 18px;
  letter-spacing: 0.01em;
}}
.summary-shell {{ display: grid; grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr); gap: 18px; align-items: start; }}
.summary-prose {{ border-top: 3px solid var(--ink); padding-top: 10px; }}
.summary-prose, .summary-prose p, .summary-prose li {{ max-width: 68ch; }}
.summary-prose h4 {{ margin: 14px 0 4px; font-size: 13px; letter-spacing: 0.03em; text-transform: uppercase; }}
.summary-prose p {{ margin: 6px 0; font-family: var(--serif); font-size: 13.5px; line-height: 1.55; }}
.summary-prose ul {{ margin: 6px 0 10px; padding-left: 20px; }}
.summary-prose li {{ margin: 3px 0; font-family: var(--serif); font-size: 13px; }}
.summary-prose hr {{ border: 0; border-top: 1px solid var(--rule); margin: 12px 0; }}
.summary-prose code {{ font-family: var(--mono); font-size: 12px; background: var(--paper); border: 1px solid var(--rule); padding: 0 3px; }}
.summary-tables {{ display: grid; gap: 14px; }}
.summary-tables h3 {{ margin: 0 0 5px; font-size: 12px; letter-spacing: 0.08em; text-transform: uppercase; color: var(--ink-2); }}
.summary-table, .findings-table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
.summary-table th, .summary-table td, .findings-table th, .findings-table td {{
  border: 1px solid var(--rule);
  padding: 5px 6px;
  text-align: left;
  vertical-align: top;
  overflow-wrap: anywhere;
}}
.summary-table th, .findings-table th {{ background: var(--paper); font-size: 10px; letter-spacing: 0.06em; text-transform: uppercase; }}
.tabular, .num {{ font-variant-numeric: tabular-nums; }}
.plain-list {{ margin: 4px 0; padding-left: 18px; }}
.jump-strip {{ display: flex; flex-wrap: wrap; gap: 6px; margin: 14px 0; }}
.jump-chip {{ font-family: var(--mono); font-size: 11px; padding: 4px 8px; background: var(--sheet); }}
.findings-schedule {{ background: var(--sheet); border: 1px solid var(--rule); margin-top: 14px; }}
.findings-schedule > summary {{ cursor: pointer; padding: 10px 12px; font-weight: 700; font-size: 13px; }}
.findings-schedule-toggle {{ display: none; }}
.findings-schedule-body {{ padding: 0 12px 12px; }}
.table-scroll {{ overflow-x: auto; }}
.findings-table {{ font-size: 11.5px; }}
.cell-pre {{ white-space: pre-wrap; }}
.badge-id {{ font-family: var(--mono); font-weight: 700; }}
.all-located-note {{ margin: 8px 0 0; color: var(--ink-2); }}
.other-table {{ margin-top: 10px; }}
.dpi-notice {{ margin: 0 0 12px; padding: 8px 10px; border: 1px solid var(--caution); border-left: 4px solid var(--caution); background: var(--caution-wash); color: var(--caution); font-size: 12px; }}
.unavailable-notice {{ margin: 0 0 12px; padding: 10px 12px; border: 1px solid var(--rule-dark); border-left: 4px solid var(--signal); background: var(--signal-wash); font-family: var(--serif); font-size: 13px; }}
.report-page-card {{ background: var(--sheet); border: 1px solid var(--rule); margin: 0 0 18px; box-shadow: 3px 3px 0 var(--rule); }}
.report-page-head {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 8px 10px; border-bottom: 1px solid var(--rule); }}
.page-no {{ font-family: var(--mono); font-size: 12px; font-weight: 700; }}
.page-badges {{ display: flex; flex-wrap: wrap; gap: 4px; }}
.report-page-stage {{ position: relative; width: 100%; overflow: hidden; background: var(--sheet); }}
.report-page-img {{ display: block; width: 100%; height: 100%; object-fit: fill; }}
.report-overlay-layer {{ position: absolute; inset: 0; }}
.hl-hit {{
  position: absolute;
  padding: 0;
  margin: 0;
  border: 1px solid var(--sev, var(--signal));
  background: transparent;
  color: inherit;
  font: inherit;
  cursor: pointer;
}}
.hl-hit.sev-error {{ border-width: 1.5px; border-color: var(--signal); background: rgba(179, 38, 30, 0.10); }}
.hl-hit.sev-warning {{ border-width: 1.5px; border-color: var(--caution); background: rgba(138, 90, 0, 0.10); }}
.hl-hit.sev-info {{ border-width: 1.5px; border-color: var(--ink); background: rgba(17, 26, 38, 0.06); }}
.hl-hit[aria-expanded="true"], .hl-hit.is-active {{ background: rgba(17, 26, 38, 0.12); }}
.hl-hit.mode-cell {{ border-style: dashed; }}
.hl-badge {{
  position: absolute;
  top: auto;
  bottom: 100%;
  left: -1px;
  display: inline-block;
  padding: 1px 4px;
  background: var(--signal);
  color: var(--sheet);
  font-family: var(--mono);
  font-size: 9px;
  font-weight: 700;
  line-height: 1.25;
  white-space: nowrap;
  pointer-events: none;
}}
.hl-badge.badge-inside {{ bottom: auto; top: 0; left: 0; }}
.hl-hit.sev-warning .hl-badge {{ background: var(--caution); }}
.hl-hit.sev-info .hl-badge {{ background: var(--ink); }}
.hl-value {{
  position: absolute;
  pointer-events: none;
  border: 2px solid var(--signal);
  background: transparent;
}}
.hl-value.sev-error {{ border-color: var(--signal); }}
.hl-value.sev-warning {{ border-color: var(--caution); }}
.hl-value.sev-info {{ border-color: var(--ink); }}
.finding-dialog {{
  position: fixed;
  top: 12px;
  left: 12px;
  z-index: 1000;
  width: min(380px, calc(100vw - 24px));
  max-height: calc(100vh - 24px);
  display: flex;
  flex-direction: column;
  background: var(--sheet);
  border: 2px solid var(--ink);
  border-top: 4px solid var(--ink);
}}
.finding-dialog.hidden {{ display: none !important; }}
.finding-dialog.is-pinned {{ border-top-color: var(--signal); }}
.dialog-head {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--rule);
}}
.dialog-title-wrap {{ display: flex; flex-wrap: wrap; align-items: center; gap: 6px; min-width: 0; }}
.dialog-badge {{ font-family: var(--mono); font-size: 11px; font-weight: 700; padding: 1px 5px; border: 1px solid var(--ink); }}
.dialog-title {{ margin: 0; font-size: 14px; font-family: var(--mono); }}
.pin-indicator {{ font-size: 10px; letter-spacing: 0.06em; text-transform: uppercase; color: var(--signal); border: 1px solid var(--signal); padding: 1px 4px; }}
.pin-indicator[hidden] {{ display: none; }}
.dialog-close {{
  border: 1px solid var(--rule-dark);
  background: var(--sheet);
  color: var(--ink);
  font-size: 18px;
  line-height: 1;
  width: 28px;
  height: 28px;
  padding: 0;
  cursor: pointer;
  flex: 0 0 auto;
}}
.dialog-tabs {{ display: flex; flex-wrap: wrap; gap: 4px; padding: 7px 10px; border-bottom: 1px solid var(--rule); background: var(--paper); }}
.dialog-tabs:empty {{ display: none; }}
.dialog-tabs[hidden] {{ display: none !important; }}
.dialog-tab {{ cursor: pointer; font-family: var(--mono); }}
.dialog-tab.is-active {{ outline: 2px solid var(--ink); outline-offset: -2px; }}
.dialog-body {{ overflow-y: auto; overscroll-behavior: contain; padding: 10px 12px 12px; }}
.dialog-location {{ font-family: var(--mono); font-size: 11px; color: var(--ink-2); border-bottom: 1px solid var(--rule); padding-bottom: 7px; margin-bottom: 8px; }}
.dialog-field {{ margin: 0 0 9px; }}
.dialog-field h4 {{ margin: 0 0 2px; font-size: 10px; letter-spacing: 0.08em; text-transform: uppercase; color: var(--ink-2); }}
.dialog-field p {{ margin: 0; font-family: var(--serif); font-size: 13px; line-height: 1.45; white-space: pre-wrap; overflow-wrap: anywhere; }}
.dialog-quote {{ margin: 8px 0 0; padding: 7px 9px; border-left: 3px solid var(--rule-dark); background: var(--paper); font-family: var(--serif); font-size: 12px; white-space: pre-wrap; overflow-wrap: anywhere; }}
.dialog-quote[hidden] {{ display: none; }}
@media (hover: hover) and (pointer: fine) {{
  .jump-chip:hover {{ border-color: var(--ink); background: var(--paper); }}
  .hl-hit:hover {{ background: rgba(17, 26, 38, 0.08); }}
  .dialog-tab:hover {{ border-color: var(--ink); }}
  .dialog-close:hover {{ color: var(--signal); border-color: var(--signal); }}
}}
@media (max-width: 860px) {{
  .sheet {{ padding: 12px; }}
  .summary-shell {{ grid-template-columns: 1fr; }}
}}
@media print {{
  * {{ print-color-adjust: exact; -webkit-print-color-adjust: exact; }}
  html, body {{ background: #ffffff; }}
  body {{ font-size: 10pt; }}
  .sheet {{ max-width: none; padding: 0; }}
  .masthead, .section-card, .findings-schedule {{ border-color: var(--rule); }}
  .report-page-card {{ break-inside: avoid; page-break-inside: avoid; box-shadow: none; }}
  #finding-dialog, .jump-strip {{ display: none !important; }}
  .findings-schedule > .findings-schedule-body {{ display: block !important; }}
  .findings-schedule::details-content {{ display: block !important; content-visibility: visible !important; }}
  .findings-schedule-toggle {{ display: none !important; }}
}}
</style>
</head>
<body>
<main class="sheet">
  <header class="masthead">
    <div class="masthead-top">
      <div>
        <div class="kicker">A6 · Operational Report Audit Dossier</div>
        <h1>{_esc(model["report_id"])}</h1>
      </div>
      <div class="verdict-chips" aria-label="Verdict counts">{verdict_html}</div>
    </div>
    <div class="meta-grid">{masthead_meta_html}</div>
  </header>

  <div class="reconciliation" role="region" aria-label="Source reconciliation">{reconciliation_html}</div>

  <section class="section-card" id="assessment-summary">
    <h2>1. Assessment Summary</h2>
    <div class="summary-shell">
      <div class="summary-prose" id="iso-output">{_render_iso_summary_html(model)}</div>
      <div class="summary-tables">
        <section><h3>KPI</h3>{kpi_table}</section>
        <section><h3>Milestones</h3>{milestone_table}</section>
        <section><h3>Not verified</h3>{not_verified_html}</section>
      </div>
    </div>
  </section>

  {jump_strip_html}

  {schedule_html}

  <section class="section-card" id="other-findings">
    <h2>Other & Unlocated Findings</h2>
    <div class="other-table">{other_section_html}</div>
  </section>

  <section class="section-card" id="report-pages">
    <h2>2. Current Report — Highlighted Pages</h2>
    {"".join(pages_section_parts)}
  </section>{support_section_html}
</main>

<div id="finding-dialog" class="finding-dialog hidden" role="dialog" aria-modal="false" aria-labelledby="dialog-title" tabindex="-1">
  <div class="dialog-head">
    <div class="dialog-title-wrap">
      <span id="dialog-badge" class="dialog-badge"></span>
      <h3 id="dialog-title" class="dialog-title"></h3>
      <span id="dialog-severity" class="sev-pill"></span>
      <span id="dialog-pin-indicator" class="pin-indicator" hidden></span>
    </div>
    <button type="button" id="dialog-close" class="dialog-close" aria-label="Close finding details">×</button>
  </div>
  <div id="dialog-tabs" class="dialog-tabs" role="tablist" aria-label="Overlapping findings"></div>
  <div class="dialog-body" id="dialog-body">
    <div id="dialog-location" class="dialog-location"></div>
    <div class="dialog-field"><h4>Failed reason</h4><p id="dialog-failed-reason"></p></div>
    <div class="dialog-field"><h4>Expected</h4><p id="dialog-expected"></p></div>
    <div class="dialog-field"><h4>Found</h4><p id="dialog-found"></p></div>
    <div class="dialog-field"><h4>Action</h4><p id="dialog-action"></p></div>
    <blockquote id="dialog-quote" class="dialog-quote" hidden></blockquote>
  </div>
</div>

<script id="findings-data" type="application/json">{findings_json}</script>
<script>
{_HTML_REPORT_SCRIPT}
</script>
</body>
</html>
"""
    return html_doc.encode("utf-8")


_HTML_REPORT_SCRIPT = r"""(function () {
  'use strict';

  var HOVER_OPEN_MS = 140;
  var HOVER_CLOSE_MS = 180;
  var VIEWPORT_MARGIN = 12;

  var dataEl = document.getElementById('findings-data');
  var findings = {};
  if (dataEl) {
    try { findings = JSON.parse(dataEl.textContent || '{}') || {}; } catch (err) { findings = {}; }
  }

  var dialog = document.getElementById('finding-dialog');
  if (!dialog) { return; }
  var dialogBadge = document.getElementById('dialog-badge');
  var dialogTitle = document.getElementById('dialog-title');
  var dialogSeverity = document.getElementById('dialog-severity');
  var dialogPin = document.getElementById('dialog-pin-indicator');
  var dialogTabs = document.getElementById('dialog-tabs');
  var dialogClose = document.getElementById('dialog-close');
  var dialogLocation = document.getElementById('dialog-location');
  var dialogFailed = document.getElementById('dialog-failed-reason');
  var dialogExpected = document.getElementById('dialog-expected');
  var dialogFound = document.getElementById('dialog-found');
  var dialogAction = document.getElementById('dialog-action');
  var dialogQuote = document.getElementById('dialog-quote');

  var isPinned = false;
  var activeBadge = null;
  var activeOccId = null;
  var activePage = null;
  var activeTrigger = null;
  var activeOverlaps = [];
  var lastTrigger = null;
  var hoverOpenTimer = null;
  var hoverCloseTimer = null;

  function clearHoverOpen() {
    if (hoverOpenTimer) { clearTimeout(hoverOpenTimer); hoverOpenTimer = null; }
  }
  function clearHoverClose() {
    if (hoverCloseTimer) { clearTimeout(hoverCloseTimer); hoverCloseTimer = null; }
  }
  function findingFor(badge) { return findings[badge] || null; }

  function occurrenceFor(badge, occId, preferredPage) {
    var f = findingFor(badge);
    if (!f || !f.occurrences || !f.occurrences.length) { return null; }
    if (occId) {
      for (var i = 0; i < f.occurrences.length; i++) {
        if (f.occurrences[i].occ_id === occId) { return f.occurrences[i]; }
      }
    }
    if (preferredPage !== null && preferredPage !== undefined) {
      for (var j = 0; j < f.occurrences.length; j++) {
        if (f.occurrences[j].page === preferredPage) { return f.occurrences[j]; }
      }
    }
    return f.occurrences[0];
  }

  function overlapsFor(trigger, badge) {
    var raw = trigger && trigger.getAttribute ? trigger.getAttribute('data-overlaps') : '';
    var list = raw ? raw.split(',') : [];
    var out = [];
    for (var i = 0; i < list.length; i++) {
      var b = list[i].trim();
      if (b && findings[b] && out.indexOf(b) === -1) { out.push(b); }
    }
    if (out.indexOf(badge) === -1) { out.unshift(badge); }
    if (!out.length) { out.push(badge); }
    return out;
  }

  function setExpanded(trigger, expanded) {
    if (trigger && trigger.setAttribute) {
      trigger.setAttribute('aria-expanded', expanded ? 'true' : 'false');
    }
  }

  function resetExpanded() {
    var hits = document.querySelectorAll('.hl-hit[aria-expanded="true"]');
    for (var i = 0; i < hits.length; i++) {
      hits[i].setAttribute('aria-expanded', 'false');
    }
  }

  function renderTabs(overlaps) {
    if (!dialogTabs) { return; }
    if (!overlaps || overlaps.length <= 1) {
      dialogTabs.innerHTML = '';
      dialogTabs.hidden = true;
      return;
    }
    dialogTabs.hidden = false;
    dialogTabs.innerHTML = '';
    for (var i = 0; i < overlaps.length; i++) {
      var badge = overlaps[i];
      var f = findingFor(badge);
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'dialog-tab sev-' + (f ? f.severity : 'info') + (badge === activeBadge ? ' is-active' : '');
      btn.setAttribute('role', 'tab');
      btn.setAttribute('data-badge', badge);
      btn.setAttribute('aria-selected', badge === activeBadge ? 'true' : 'false');
      btn.setAttribute('tabindex', badge === activeBadge ? '0' : '-1');
      btn.textContent = badge + (f ? ' ' + f.check + ' · ' + String(f.severity).toUpperCase() : '');
      dialogTabs.appendChild(btn);
    }
  }

  function renderDialogContent() {
    var finding = findingFor(activeBadge);
    if (!finding) { return; }
    var occ = occurrenceFor(activeBadge, activeOccId, activePage);
    if (occ) {
      activeOccId = occ.occ_id;
      activePage = occ.page;
    }
    if (dialogBadge) { dialogBadge.textContent = finding.badge_id || activeBadge; }
    if (dialogTitle) { dialogTitle.textContent = finding.check || ''; }
    if (dialogSeverity) {
      dialogSeverity.textContent = String(finding.severity || 'info').toUpperCase();
      dialogSeverity.className = 'sev-pill sev-' + (finding.severity || 'info');
    }
    if (dialogPin) {
      dialogPin.hidden = !isPinned;
      dialogPin.textContent = isPinned ? 'Pinned' : '';
    }
    if (dialogLocation) {
      if (occ) {
        var docPrefix = occ.doc_label ? occ.doc_label + ' · ' : '';
        dialogLocation.textContent = docPrefix + 'Section: ' + (occ.section || finding.section || '—') + ' — Page ' + occ.page;
      } else {
        dialogLocation.textContent = 'Section: ' + (finding.section || '—');
      }
    }
    if (dialogFailed) { dialogFailed.textContent = finding.failed_reason || '—'; }
    if (dialogExpected) { dialogExpected.textContent = finding.expected || '—'; }
    if (dialogFound) { dialogFound.textContent = finding.found || '—'; }
    if (dialogAction) { dialogAction.textContent = finding.action || '—'; }
    if (dialogQuote) {
      if (finding.quote) {
        dialogQuote.textContent = finding.quote;
        dialogQuote.hidden = false;
      } else {
        dialogQuote.textContent = '';
        dialogQuote.hidden = true;
      }
    }
    if (activeTrigger) { setExpanded(activeTrigger, true); }
  }

  function selectBadge(badge, updateFocus) {
    if (!findingFor(badge)) { return; }
    activeBadge = badge;
    var occ = occurrenceFor(badge, activeOccId, activePage);
    if (occ) {
      activeOccId = occ.occ_id;
      activePage = occ.page;
    }
    renderTabs(activeOverlaps);
    renderDialogContent();
    positionDialog(lastTrigger);
    if (updateFocus && dialogTabs) {
      var tab = dialogTabs.querySelector('.dialog-tab.is-active') || dialogTabs.querySelector('.dialog-tab');
      if (tab && tab.focus) {
        try { tab.focus({ preventScroll: true }); } catch (err) { tab.focus(); }
      }
    }
  }

  function positionDialog(trigger) {
    if (!dialog) { return; }
    if (dialog.classList.contains('hidden')) { return; }
    var vw = window.innerWidth || document.documentElement.clientWidth || 1024;
    var vh = window.innerHeight || document.documentElement.clientHeight || 768;
    var margin = VIEWPORT_MARGIN;
    var dw = dialog.offsetWidth || 360;
    var dh = dialog.offsetHeight || 240;
    var left = margin;
    var top = margin;
    if (trigger && trigger.getBoundingClientRect) {
      var rect = trigger.getBoundingClientRect();
      left = rect.right + 10;
      if (left + dw > vw - margin) {
        left = rect.left - dw - 10;
      }
      top = rect.bottom + 8;
      if (top + dh > vh - margin) {
        top = rect.top - dh - 8;
      }
    }
    if (left < margin) { left = margin; }
    if (left + dw > vw - margin) { left = Math.max(margin, vw - margin - dw); }
    if (top < margin) { top = margin; }
    if (top + dh > vh - margin) { top = Math.max(margin, vh - margin - dh); }
    dialog.style.left = Math.round(left) + 'px';
    dialog.style.top = Math.round(top) + 'px';
    dialog.style.right = 'auto';
    dialog.style.bottom = 'auto';
  }

  function openDialog(trigger, pin, preferredBadge) {
    if (!trigger) { return; }
    clearHoverOpen();
    clearHoverClose();
    var badge = trigger.getAttribute('data-badge') || '';
    var occId = trigger.getAttribute('data-occ') || '';
    if (!findingFor(badge)) { return; }
    resetExpanded();
    activeTrigger = trigger;
    lastTrigger = trigger;
    activeOverlaps = overlapsFor(trigger, badge);
    activeBadge = (preferredBadge && findingFor(preferredBadge)) ? preferredBadge : (activeOverlaps.length > 1 ? activeOverlaps[0] : badge);
    activeOccId = occId;
    activePage = null;
    var triggerOcc = occurrenceFor(badge, occId, null);
    activePage = triggerOcc ? triggerOcc.page : null;
    var occ = occurrenceFor(activeBadge, activeBadge === badge ? occId : null, activePage);
    if (occ) {
      activeOccId = occ.occ_id;
      activePage = occ.page;
    }
    isPinned = !!pin;
    dialog.classList.remove('hidden');
    dialog.classList.toggle('is-pinned', isPinned);
    renderTabs(activeOverlaps);
    renderDialogContent();
    setExpanded(trigger, true);
    positionDialog(trigger);
    if (isPinned) {
      var focusEl = dialogClose;
      if (activeOverlaps.length > 1 && dialogTabs) {
        var activeTab = dialogTabs.querySelector('.dialog-tab.is-active') || dialogTabs.querySelector('.dialog-tab');
        if (activeTab) { focusEl = activeTab; }
      }
      if (focusEl && focusEl.focus) {
        try { focusEl.focus({ preventScroll: true }); } catch (err) { focusEl.focus(); }
      }
    }
  }

  function closeDialog(restoreFocus) {
    clearHoverOpen();
    clearHoverClose();
    isPinned = false;
    dialog.classList.add('hidden');
    dialog.classList.remove('is-pinned');
    resetExpanded();
    if (dialogPin) {
      dialogPin.hidden = true;
      dialogPin.textContent = '';
    }
    activeTrigger = null;
    activeBadge = null;
    activeOccId = null;
    activePage = null;
    activeOverlaps = [];
    if (dialogTabs) {
      dialogTabs.innerHTML = '';
      dialogTabs.hidden = true;
    }
    if (restoreFocus && lastTrigger && document.contains(lastTrigger)) {
      try { lastTrigger.focus({ preventScroll: true }); } catch (err) { lastTrigger.focus(); }
    }
  }

  function scheduleHoverClose() {
    if (isPinned) { return; }
    clearHoverClose();
    hoverCloseTimer = setTimeout(function () {
      hoverCloseTimer = null;
      if (!isPinned) { closeDialog(false); }
    }, HOVER_CLOSE_MS);
  }

  var hoverCapable = false;
  if (window.matchMedia) {
    hoverCapable = window.matchMedia('(hover: hover)').matches;
  }
  if (hoverCapable) {
    document.addEventListener('mouseover', function (event) {
      var target = event.target;
      if (!target || !target.closest) { return; }
      if (target.closest('#finding-dialog')) {
        clearHoverClose();
        clearHoverOpen();
        return;
      }
      var hit = target.closest('.hl-hit');
      if (!hit) { return; }
      clearHoverClose();
      clearHoverOpen();
      if (isPinned) { return; }
      hoverOpenTimer = setTimeout(function () {
        hoverOpenTimer = null;
        if (!isPinned) { openDialog(hit, false); }
      }, HOVER_OPEN_MS);
    });
    document.addEventListener('mouseout', function (event) {
      var target = event.target;
      if (!target || !target.closest) { return; }
      var hit = target.closest('.hl-hit');
      if (hit) {
        if (isPinned) { return; }
        var related = event.relatedTarget;
        if (related && hit.contains && hit.contains(related)) { return; }
        clearHoverOpen();
        scheduleHoverClose();
        return;
      }
      var inDialog = target.closest('#finding-dialog');
      if (inDialog) {
        if (isPinned) { return; }
        var related2 = event.relatedTarget;
        if (related2 && dialog.contains && dialog.contains(related2)) { return; }
        scheduleHoverClose();
      }
    });
  }

  document.addEventListener('click', function (event) {
    var target = event.target;
    if (!target || !target.closest) { return; }
    var hit = target.closest('.hl-hit');
    if (hit) {
      event.preventDefault();
      openDialog(hit, true);
      return;
    }
    var chip = target.closest('.jump-chip');
    if (chip) {
      event.preventDefault();
      var occId = chip.getAttribute('data-jump-occ') || '';
      if (!occId) {
        var href = chip.getAttribute('href') || '';
        if (href.indexOf('#occ-') === 0) { occId = href.slice(5); }
      }
      var targetHit = occId ? document.getElementById('occ-' + occId) : null;
      if (!targetHit && occId) {
        var escapedId = occId.replace(/"/g, '\\"');
        targetHit = document.querySelector('.hl-hit[data-occ="' + escapedId + '"]');
      }
      if (targetHit) {
        if (targetHit.scrollIntoView) {
          try { targetHit.scrollIntoView({ behavior: 'smooth', block: 'center' }); }
          catch (err) { targetHit.scrollIntoView(); }
        }
        openDialog(targetHit, true, chip.getAttribute('data-jump-badge') || '');
      }
      return;
    }
    if (target.closest('#finding-dialog')) {
      var tab = target.closest('.dialog-tab');
      if (tab) {
        event.preventDefault();
        selectBadge(tab.getAttribute('data-badge') || '', false);
        return;
      }
      var closeBtn = target.closest('#dialog-close');
      if (closeBtn) {
        event.preventDefault();
        closeDialog(true);
      }
      return;
    }
    if (!dialog.classList.contains('hidden')) {
      closeDialog(true);
    }
  });

  document.addEventListener('keydown', function (event) {
    var key = event.key;
    if (key === 'Escape') {
      if (!dialog.classList.contains('hidden')) {
        event.preventDefault();
        closeDialog(true);
      }
      return;
    }
    var target = event.target;
    if (!target || !target.closest) { return; }
    var hit = target.closest('.hl-hit');
    if (hit && (key === 'Enter' || key === ' ' || key === 'Spacebar')) {
      event.preventDefault();
      openDialog(hit, true);
      return;
    }
    var tabs = target.closest('#dialog-tabs');
    if (tabs && (key === 'ArrowLeft' || key === 'ArrowRight')) {
      var tabButtons = dialogTabs ? dialogTabs.querySelectorAll('.dialog-tab') : [];
      if (tabButtons.length > 1) {
        event.preventDefault();
        var currentIndex = -1;
        for (var i = 0; i < tabButtons.length; i++) {
          if (tabButtons[i].getAttribute('data-badge') === activeBadge) {
            currentIndex = i;
            break;
          }
        }
        if (currentIndex < 0) { currentIndex = 0; }
        var step = key === 'ArrowRight' ? 1 : -1;
        var nextIndex = (currentIndex + step + tabButtons.length) % tabButtons.length;
        var nextBadge = tabButtons[nextIndex].getAttribute('data-badge') || '';
        selectBadge(nextBadge, true);
      }
    }
  });

  document.addEventListener('keyup', function (event) {
    if (event.key === ' ' || event.key === 'Spacebar') {
      var target = event.target;
      if (target && target.closest && target.closest('.hl-hit')) {
        event.preventDefault();
      }
    }
  });

  function repositionDialog() {
    if (!dialog.classList.contains('hidden')) {
      positionDialog(lastTrigger);
    }
  }
  window.addEventListener('resize', repositionDialog, { passive: true });
  window.addEventListener('scroll', repositionDialog, { passive: true, capture: true });
})();"""


# ---------------------------------------------------------------------------
# PDF cover pages — Story primary + vector fallback
# ---------------------------------------------------------------------------

def _build_cover_pdf_html(model: dict[str, Any]) -> str:
    findings = model["findings"]
    located = model["located_findings"]
    other = model["other_or_unlocated_findings"]
    counts = model["source_counts"]

    meta_rows = [
        ("Report ID", model["report_id"]),
        ("Generated", model["created_at_iso"] or "—"),
        ("Request UUID", model["request_uuid"] or "—"),
        ("Attempt", str(model["attempt"])),
        ("Current Report", model["report_filename"] or "—"),
    ]
    if model.get("support_present"):
        meta_rows.append(("Supporting Document", model["support_filename"] or "—"))
    meta_rows.extend([
        ("Verdict", model["verdict_status"] or "—"),
        (
            "Verdict chips",
            f'Error {model["error_count"]} · Warning {model["warning_count"]} · Total {len(findings)}',
        ),
    ])
    meta_html = "".join(
        f"<tr><td><b>{_esc(label)}</b></td><td>{_esc(value)}</td></tr>"
        for label, value in meta_rows
    )
    recon_text = " | ".join(_build_recon_items(model))

    iso_html = _render_iso_summary_html(model)

    if model["kpis"]:
        kpi_rows = "".join(
            "<tr>"
            f"<td>{_esc(k['kpi_id'])}</td>"
            f"<td>{_esc(k['label'])}</td>"
            f"<td>{_esc(k['target'])} → {_esc(k['actual'])}</td>"
            f"<td>{_esc(k['achievement'])}</td>"
            "</tr>"
            for k in model["kpis"]
        )
        kpi_html = (
            "<table><thead><tr><th>KPI</th><th>Label</th>"
            "<th>Target → Actual</th><th>Achievement</th></tr></thead>"
            f"<tbody>{kpi_rows}</tbody></table>"
        )
    else:
        kpi_html = "<p>No KPI data.</p>"

    if model["milestones"]:
        ms_rows = "".join(
            "<tr>"
            f"<td>#{_esc(m['milestone_no'])}</td>"
            f"<td>{_esc(m['activity'])}</td>"
            f"<td>{_esc(m['result'])}</td>"
            "</tr>"
            for m in model["milestones"]
        )
        ms_html = (
            "<table><thead><tr><th>#</th><th>Activity</th>"
            f"<th>Result</th></tr></thead><tbody>{ms_rows}</tbody></table>"
        )
    else:
        ms_html = "<p>No milestone data.</p>"

    if model["not_verified"]:
        nv_html = "<ul>" + "".join(
            f"<li>{_esc(item)}</li>" for item in model["not_verified"]
        ) + "</ul>"
    else:
        nv_html = "<p>None.</p>"

    if located:
        schedule_rows = "".join(
            "<tr>"
            f"<td>{_esc(_format_pdf_link_token(finding))}</td>"
            f"<td>{_esc(finding['check'])}</td>"
            f"<td>{_esc(finding['severity'].upper())}</td>"
            f"<td>{_esc(finding['section'])}</td>"
            f"<td>{_esc(finding['failed_reason'])}</td>"
            f"<td>{_esc(finding['expected'])}</td>"
            f"<td>{_esc(finding['found'])}</td>"
            f"<td>{_esc(finding['action'])}</td>"
            "</tr>"
            for finding in located
        )
        schedule_html = (
            "<table><thead><tr><th>Ref</th><th>Rule</th><th>Severity</th>"
            "<th>Section</th><th>Failed reason</th><th>Expected</th>"
            "<th>Found</th><th>Action</th></tr></thead>"
            f"<tbody>{schedule_rows}</tbody></table>"
        )
    else:
        schedule_html = "<p>No located findings.</p>"

    if other:
        other_rows = "".join(
            "<tr>"
            f"<td>{_esc(finding['badge_id'])}</td>"
            f"<td>{_esc(finding['check'])}</td>"
            f"<td>{_esc(finding['severity'].upper())}</td>"
            f"<td>{_esc(finding['source_label'])} · {_esc(finding['section'])}</td>"
            f"<td>{_esc(finding['failed_reason'])}</td>"
            f"<td>{_esc(finding['expected'])}</td>"
            f"<td>{_esc(finding['found'])}</td>"
            f"<td>{_esc(finding['action'])}</td>"
            "</tr>"
            for finding in other
        )
        other_html = (
            "<table><thead><tr><th>#</th><th>Rule</th><th>Severity</th>"
            "<th>Source & Section</th><th>Failed reason</th>"
            "<th>Expected</th><th>Found</th><th>Action</th></tr></thead>"
            f"<tbody>{other_rows}</tbody></table>"
        )
    else:
        other_html = f"<p>{_esc(_build_other_empty_note(model))}</p>"

    notice_parts: list[str] = []
    if not model["report_pdf_available"]:
        reason = model.get("report_unavailable_reason") or _REPORT_UNAVAILABLE_REASON
        notice_parts.append(f'<p class="notice">{_esc(reason)}</p>')
    if model.get("support_present") and not model.get("support_pdf_available"):
        sup_reason = model.get("support_unavailable_reason") or _SUPPORT_UNAVAILABLE_REASON
        notice_parts.append(f'<p class="notice">{_esc(sup_reason)}</p>')
    notice_html = "".join(notice_parts)
    schedule_heading = (
        "2. Findings Reference Schedule (Current Report &amp; Supporting Document)"
        if model.get("support_present")
        else "2. Findings Reference Schedule (Located on Current Report)"
    )

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
body {{ font-family: sans-serif; font-size: 8.5pt; color: #111a26; line-height: 1.35; }}
h1 {{ font-size: 17pt; margin: 2pt 0 6pt 0; }}
h2 {{ font-size: 12pt; margin: 14pt 0 5pt 0; border-bottom: 1pt solid #111a26; padding-bottom: 2pt; }}
h3 {{ font-size: 9.5pt; margin: 9pt 0 3pt 0; }}
h4 {{ font-size: 9pt; margin: 7pt 0 2pt 0; }}
p {{ margin: 3pt 0; }}
ul {{ margin: 3pt 0 5pt 0; padding-left: 16pt; }}
li {{ margin: 1pt 0; }}
hr {{ border: 0; border-top: 0.5pt solid #c9d2dc; margin: 7pt 0; }}
code {{ font-family: monospace; font-size: 8pt; }}
.kicker {{ font-size: 8pt; letter-spacing: 1pt; text-transform: uppercase; }}
.notice {{ border: 0.75pt solid #b3261e; padding: 5pt 7pt; margin: 7pt 0; }}
.meta {{ width: 100%; border-collapse: collapse; margin: 5pt 0; }}
.meta td {{ border: 0; padding: 1pt 4pt 1pt 0; vertical-align: top; }}
table {{ width: 100%; border-collapse: collapse; margin: 4pt 0 7pt 0; }}
th, td {{ border: 0.5pt solid #98a6b5; padding: 2pt 3pt; vertical-align: top; text-align: left; font-size: 7.7pt; }}
th {{ background-color: #e9edf2; font-size: 7.2pt; }}
.recon {{ border-top: 1pt solid #c9d2dc; border-bottom: 1pt solid #c9d2dc; padding: 4pt 0; margin: 6pt 0; font-size: 8pt; }}
</style>
</head>
<body>
<div class="kicker">A6 · Operational Report Audit Dossier</div>
<h1>{_esc(model["report_id"])}</h1>
<table class="meta">{meta_html}</table>
<div class="recon"><b>Source reconciliation</b><br/>{_esc(recon_text)}</div>
{notice_html}
<h2>1. Assessment Summary</h2>
<h4>ISO 24495 summary</h4>
{iso_html}
<h4>KPI</h4>
{kpi_html}
<h4>Milestones</h4>
{ms_html}
<h4>Not verified</h4>
{nv_html}
<h2>{schedule_heading}</h2>
{schedule_html}
<h2>3. Other & Unlocated Findings</h2>
{other_html}
</body>
</html>"""


def _render_cover_pages_story(model: dict[str, Any]) -> pymupdf.Document:
    cover_html = _build_cover_pdf_html(model)
    buf = io.BytesIO()
    writer = pymupdf.DocumentWriter(buf)
    closed = False
    try:
        story = pymupdf.Story(html=cover_html)
        mediabox = pymupdf.Rect(0, 0, _A4_WIDTH, _A4_HEIGHT)
        where = pymupdf.Rect(38, 42, 557.28, 800)
        more = 1
        placed = 0
        while more:
            device = writer.begin_page(mediabox)
            more, _ = story.place(where)
            story.draw(device)
            writer.end_page()
            placed += 1
            if placed > 300:
                raise RuntimeError("cover story pagination exceeded limit")
        writer.close()
        closed = True
    finally:
        if not closed:
            try:
                writer.close()
            except Exception:
                pass
    data = buf.getvalue()
    if not data:
        raise RuntimeError("cover story produced no PDF data")
    return pymupdf.open("pdf", data)


def _render_cover_pages_vector_fallback(model: dict[str, Any]) -> pymupdf.Document:
    page_w = _A4_WIDTH
    page_h = _A4_HEIGHT
    margin_l = 38.0
    margin_r = 38.0
    margin_t = 42.0
    margin_b = 42.0
    max_w = page_w - margin_l - margin_r

    doc = pymupdf.open()
    font = pymupdf.Font("cjk")
    state: dict[str, Any] = {"page": None, "tw": None, "y": margin_t, "page_no": 0}

    def flush_page() -> None:
        page = state.get("page")
        tw = state.get("tw")
        if page is not None and tw is not None:
            tw.write_text(page)
            state["page"] = None
            state["tw"] = None

    def new_page() -> None:
        flush_page()
        page = doc.new_page(width=page_w, height=page_h)
        state["page"] = page
        state["tw"] = pymupdf.TextWriter(page.rect)
        state["y"] = margin_t
        state["page_no"] = int(state["page_no"]) + 1

    def space(height: float) -> None:
        if state["page"] is None:
            new_page()
        if float(state["y"]) + height > page_h - margin_b:
            new_page()

    def draw_rule() -> None:
        if state["page"] is None:
            new_page()
        y = float(state["y"])
        if y + 4.0 > page_h - margin_b:
            new_page()
            y = float(state["y"])
        y = float(state["y"])
        state["page"].draw_line(
            (margin_l, y),
            (page_w - margin_r, y),
            color=(0.78, 0.82, 0.86),
            width=0.6,
        )
        state["y"] = y + 4.0

    def wrap_text(text: str, size: float, width: float) -> list[str]:
        lines: list[str] = []
        raw = str(text if text is not None else "")
        raw_lines = raw.splitlines()
        if not raw_lines:
            return [""]
        for raw_line in raw_lines:
            raw_line = raw_line.replace("\t", " ")
            if raw_line == "":
                lines.append("")
                continue
            words = raw_line.split(" ")
            current = ""
            for word in words:
                candidate = word if not current else current + " " + word
                if font.text_length(candidate, fontsize=size) <= width:
                    current = candidate
                else:
                    if current:
                        lines.append(current)
                        current = ""
                    if font.text_length(word, fontsize=size) <= width:
                        current = word
                    else:
                        chunk = ""
                        for ch in word:
                            if (
                                not chunk
                                or font.text_length(chunk + ch, fontsize=size) <= width
                            ):
                                chunk += ch
                            else:
                                lines.append(chunk)
                                chunk = ch
                        current = chunk
            if current:
                lines.append(current)
        return lines or [""]

    def write_line(
        text: str,
        size: float = 8.7,
        *,
        x: float = margin_l,
        gap_before: float = 0.0,
    ) -> None:
        if state["page"] is None:
            new_page()
        if gap_before:
            state["y"] = float(state["y"]) + gap_before
        line_h = size * 1.36
        space(line_h)
        state["tw"].append(
            (x, float(state["y"]) + size),
            str(text),
            font=font,
            fontsize=size,
        )
        state["y"] = float(state["y"]) + line_h

    def write_block(
        text: str,
        size: float = 8.7,
        *,
        x: float = margin_l,
        gap_before: float = 0.0,
        gap_after: float = 0.0,
    ) -> None:
        if state["page"] is None:
            new_page()
        if gap_before:
            state["y"] = float(state["y"]) + gap_before
        width = max(40.0, page_w - margin_r - x)
        for line in wrap_text(text, size, width):
            if line == "":
                state["y"] = float(state["y"]) + size * 0.7
                continue
            write_line(line, size, x=x)
        if gap_after:
            state["y"] = float(state["y"]) + gap_after

    def write_heading(text: str, size: float = 12.0) -> None:
        state["y"] = float(state["y"]) + 8.0
        write_block(text, size)
        draw_rule()

    new_page()
    write_line("A6 · Operational Report Audit Dossier", 9.0)
    write_block(model["report_id"], 17.0, gap_before=2.0)
    write_line(f"Report ID: {model['report_id']}", 8.5, gap_before=4.0)
    write_line(f"Generated: {model['created_at_iso'] or '—'}", 8.5)
    write_line(f"Request UUID: {model['request_uuid'] or '—'}", 8.5)
    write_line(f"Attempt: {model['attempt']}", 8.5)
    write_line(f"Current Report: {model['report_filename'] or '—'}", 8.5)
    if model.get("support_present"):
        write_line(f"Supporting Document: {model['support_filename'] or '—'}", 8.5)
    write_line(f"Verdict: {model['verdict_status'] or '—'}", 8.5)
    write_line(
        f"Error: {model['error_count']} · Warning: {model['warning_count']} · "
        f"Total: {len(model['findings'])}",
        8.5,
    )
    draw_rule()
    write_block("Source reconciliation: " + " | ".join(_build_recon_items(model)), 8.3, gap_before=4.0)

    if not model["report_pdf_available"]:
        write_block(
            model.get("report_unavailable_reason") or _REPORT_UNAVAILABLE_REASON,
            8.5,
            gap_before=5.0,
        )
    if model.get("support_present") and not model.get("support_pdf_available"):
        write_block(
            model.get("support_unavailable_reason") or _SUPPORT_UNAVAILABLE_REASON,
            8.5,
            gap_before=5.0,
        )

    write_heading("1. Assessment Summary")
    iso_text = str(model.get("iso_markdown") or "")
    if iso_text.strip():
        for raw_line in iso_text.splitlines():
            line = raw_line.strip()
            if not line:
                state["y"] = float(state["y"]) + 2.5
                continue
            if re.fullmatch(r"-{3,}", line):
                draw_rule()
                continue
            if line.startswith("- "):
                write_block("• " + _strip_markdown_inline(line[2:]), 8.2, x=margin_l + 8.0)
                continue
            if re.fullmatch(r"\*\*.+\*\*", line) and len(line) > 4:
                write_block(_strip_markdown_inline(line[2:-2]), 9.6, gap_before=4.0)
                continue
            write_block(_strip_markdown_inline(line), 8.3)
    elif model["summary_lines"]:
        for sl in model["summary_lines"]:
            write_block("• " + str(sl), 8.2, x=margin_l + 8.0)
    else:
        write_block("No ISO summary in this output.", 8.3)

    write_line("KPI", 9.5, gap_before=7.0)
    if model["kpis"]:
        for k in model["kpis"]:
            write_block(
                f"{k['kpi_id']} {k['label']} — target {k['target']}, "
                f"actual {k['actual']} — {k['achievement']}",
                8.1,
                x=margin_l + 8.0,
            )
    else:
        write_block("No KPI data.", 8.1, x=margin_l + 8.0)

    write_line("Milestones", 9.5, gap_before=6.0)
    if model["milestones"]:
        for m in model["milestones"]:
            write_block(
                f"#{m['milestone_no']} {m['activity']} — {m['result']}",
                8.1,
                x=margin_l + 8.0,
            )
    else:
        write_block("No milestone data.", 8.1, x=margin_l + 8.0)

    write_line("Not verified", 9.5, gap_before=6.0)
    if model["not_verified"]:
        for item in model["not_verified"]:
            write_block("• " + str(item), 8.1, x=margin_l + 8.0)
    else:
        write_block("None.", 8.1, x=margin_l + 8.0)

    fallback_schedule_heading = (
        "2. Findings Reference Schedule (Current Report & Supporting Document)"
        if model.get("support_present")
        else "2. Findings Reference Schedule (Located on Current Report)"
    )
    write_heading(fallback_schedule_heading)
    if model["located_findings"]:
        for finding in model["located_findings"]:
            token = _format_pdf_link_token(finding)
            write_line(token, 9.2, gap_before=3.0)
            write_block(
                f"Rule: {finding['check']} | Severity: {finding['severity'].upper()} | "
                f"Section: {finding['section']}",
                8.0,
                x=margin_l + 8.0,
            )
            write_block(
                f"Failed reason: {finding['failed_reason']}",
                8.0,
                x=margin_l + 8.0,
            )
            write_block(f"Expected: {finding['expected']}", 8.0, x=margin_l + 8.0)
            write_block(f"Found: {finding['found']}", 8.0, x=margin_l + 8.0)
            write_block(f"Action: {finding['action']}", 8.0, x=margin_l + 8.0)
    else:
        write_block("No located findings.", 8.2)

    write_heading("3. Other & Unlocated Findings")
    if model["other_or_unlocated_findings"]:
        for finding in model["other_or_unlocated_findings"]:
            write_line(
                f"{finding['badge_id']} · {finding['check']} · "
                f"{finding['severity'].upper()} · {finding['source_label']}",
                8.8,
                gap_before=3.0,
            )
            write_block(
                f"Section: {finding['section']} | Failed reason: {finding['failed_reason']}",
                8.0,
                x=margin_l + 8.0,
            )
            write_block(f"Expected: {finding['expected']}", 8.0, x=margin_l + 8.0)
            write_block(f"Found: {finding['found']}", 8.0, x=margin_l + 8.0)
            write_block(f"Action: {finding['action']}", 8.0, x=margin_l + 8.0)
    else:
        write_block(_build_other_empty_note(model), 8.2)

    flush_page()
    return doc


# ---------------------------------------------------------------------------
# Public: PDF export
# ---------------------------------------------------------------------------

def _clamp_pdf_rect(
    rect: list[float],
    page_rect: pymupdf.Rect,
    pw: float,
    ph: float,
) -> Optional[pymupdf.Rect]:
    try:
        x0 = max(0.0, min(1.0, float(rect[0])))
        y0 = max(0.0, min(1.0, float(rect[1])))
        x1 = max(0.0, min(1.0, float(rect[2])))
        y1 = max(0.0, min(1.0, float(rect[3])))
    except (TypeError, ValueError, IndexError):
        return None
    if x1 <= x0 or y1 <= y0:
        return None
    out = pymupdf.Rect(x0 * pw, y0 * ph, x1 * pw, y1 * ph)
    out = pymupdf.Rect(
        max(page_rect.x0, out.x0),
        max(page_rect.y0, out.y0),
        min(page_rect.x1, out.x1),
        min(page_rect.y1, out.y1),
    )
    if out.width <= 0 or out.height <= 0:
        return None
    return out


def render_pdf_report(
    run_dir: Path,
    run_info: dict[str, Any],
    *,
    _force_vector_fallback: bool = False,
) -> bytes:
    model = build_export_model(run_dir, run_info)

    if _force_vector_fallback:
        out_doc = _render_cover_pages_vector_fallback(model)
    else:
        try:
            out_doc = _render_cover_pages_story(model)
        except Exception:
            out_doc = _render_cover_pages_vector_fallback(model)

    try:
        cover_count = out_doc.page_count
        report_start_idx: Optional[int] = None
        report_pages_inserted = 0
        support_start_idx: Optional[int] = None
        support_pages_inserted = 0

        if model["report_pdf_available"] and model.get("report_pdf_path"):
            report_start_idx = out_doc.page_count
            rep_doc = pymupdf.open(str(model["report_pdf_path"]))
            try:
                report_pages_inserted = rep_doc.page_count
                out_doc.insert_pdf(rep_doc)
            finally:
                rep_doc.close()

        if model["support_pdf_available"] and model.get("support_pdf_path"):
            support_start_idx = out_doc.page_count
            sup_doc = pymupdf.open(str(model["support_pdf_path"]))
            try:
                support_pages_inserted = sup_doc.page_count
                out_doc.insert_pdf(sup_doc)
            finally:
                sup_doc.close()

        toc: list[list[Any]] = [[1, "Assessment Summary", 1]]
        if report_start_idx is not None and report_pages_inserted > 0:
            toc.append([1, "Current Report", report_start_idx + 1])
        if support_start_idx is not None and support_pages_inserted > 0:
            toc.append([1, "Supporting Document", support_start_idx + 1])
        try:
            out_doc.set_toc(toc)
        except Exception:
            pass

        def _base_idx_for_role(doc_role: str) -> Optional[int]:
            if doc_role == "report_final":
                return report_start_idx
            if doc_role == "supporting_doc":
                return support_start_idx
            return None

        # Internal LINK_GOTO links on cover pages
        for finding in model["located_findings"]:
            primary_page = finding.get("primary_page")
            primary_doc_role = finding.get("primary_doc_role") or "report_final"
            base_idx = _base_idx_for_role(primary_doc_role)
            if (
                base_idx is None
                or not isinstance(primary_page, int)
                or isinstance(primary_page, bool)
                or primary_page < 1
            ):
                continue
            target_idx = base_idx + primary_page - 1
            if target_idx < 0 or target_idx >= out_doc.page_count:
                continue
            role_occs = (
                finding.get("report_occurrences")
                if primary_doc_role == "report_final"
                else finding.get("support_occurrences")
            ) or []
            if not role_occs or not role_occs[0].get("rects"):
                continue
            first_rect = role_occs[0]["rects"][0]
            target_page_h = float(out_doc[target_idx].rect.height)
            target_y = max(24.0, float(first_rect[1]) * target_page_h - 24.0)
            token = _format_pdf_link_token(finding)
            hits: list[tuple[int, pymupdf.Rect]] = []
            for cover_idx in range(cover_count):
                cover_page = out_doc[cover_idx]
                for hit in cover_page.search_for(token):
                    hits.append((cover_idx, hit))
            if not hits:
                badge = finding["badge_id"]
                for cover_idx in range(cover_count):
                    cover_page = out_doc[cover_idx]
                    for hit in cover_page.search_for(badge):
                        hits.append((cover_idx, hit))
            for cover_idx, hit in hits:
                try:
                    cover_page = out_doc[cover_idx]
                    cover_page.insert_link(
                        {
                            "kind": pymupdf.LINK_GOTO,
                            "from": hit,
                            "page": target_idx,
                            "to": pymupdf.Point(36.0, target_y),
                        }
                    )
                except Exception:
                    pass

        helv = pymupdf.Font("helv")
        for finding in model["located_findings"]:
            stroke_rgb = _PDF_SEVERITY_COLORS.get(
                finding["severity"], _PDF_SEVERITY_COLORS["info"]
            )
            for occ in finding.get("occurrences") or []:
                base_idx = _base_idx_for_role(occ.get("doc_role") or "report_final")
                page_num = occ.get("page")
                if (
                    base_idx is None
                    or not isinstance(page_num, int)
                    or isinstance(page_num, bool)
                    or page_num < 1
                ):
                    continue
                target_index = base_idx + page_num - 1
                if target_index < 0 or target_index >= out_doc.page_count:
                    continue
                target_page = out_doc[target_index]
                page_rect = target_page.rect
                pw = float(page_rect.width)
                ph = float(page_rect.height)

                pdf_rects: list[pymupdf.Rect] = []
                for rect in occ.get("rects") or []:
                    clamped = _clamp_pdf_rect(rect, page_rect, pw, ph)
                    if clamped is not None:
                        pdf_rects.append(clamped)
                if not pdf_rects:
                    continue

                for r in pdf_rects:
                    target_page.draw_rect(
                        r, color=stroke_rgb, width=1.1, overlay=True
                    )

                for value_rect in occ.get("value_rects") or []:
                    vr = _clamp_pdf_rect(value_rect, page_rect, pw, ph)
                    if vr is not None:
                        target_page.draw_rect(
                            vr, color=stroke_rgb, width=2.0, overlay=True
                        )

                # Compact callout badge near first rect (clamped inside page)
                first = pdf_rects[0]
                badge_text = f"{occ['badge_id']} {finding['check']}"
                font_size = 7.5
                text_w = helv.text_length(badge_text, fontsize=font_size) + 6.0
                badge_h = 11.5
                bx0 = first.x0
                if bx0 + text_w > pw - 2.0:
                    bx0 = pw - text_w - 2.0
                if bx0 < 2.0:
                    bx0 = 2.0
                by0 = first.y0 - badge_h
                if by0 < 2.0:
                    by0 = first.y0 + 1.0
                if by0 + badge_h > ph - 2.0:
                    by0 = max(2.0, ph - badge_h - 2.0)
                badge_rect = pymupdf.Rect(
                    bx0,
                    by0,
                    min(pw - 2.0, bx0 + text_w),
                    by0 + badge_h,
                )
                target_page.draw_rect(
                    badge_rect,
                    color=stroke_rgb,
                    fill=stroke_rgb,
                    width=0.4,
                    overlay=True,
                )
                try:
                    target_page.insert_text(
                        (badge_rect.x0 + 3.0, badge_rect.y1 - 3.0),
                        badge_text,
                        fontname="helv",
                        fontsize=font_size,
                        color=(1.0, 1.0, 1.0),
                        overlay=True,
                    )
                except Exception:
                    pass

                # Multi-quad native /Highlight annotation keeps text selectable
                annot = target_page.add_highlight_annot(
                    [r.quad for r in pdf_rects]
                )
                if annot is None:
                    continue
                annot.set_colors(stroke=stroke_rgb)
                doc_label = occ.get("doc_label") or _SOURCE_LABELS["report_final"]
                annot.set_info(
                    title=(
                        f"{occ['badge_id']} {finding['check']} · "
                        f"{finding['severity'].upper()}"
                    ),
                    subject=f"{doc_label} · {occ['section']} (p. {page_num})",
                    content=(
                        f"Failed reason: {finding['failed_reason']}\n\n"
                        f"Expected: {finding['expected']}\n"
                        f"Found: {finding['found']}\n"
                        f"Action: {finding['action']}"
                    ),
                )
                r0 = pdf_rects[0]
                popup_w, popup_h = 210.0, 110.0
                px0 = r0.x1 + 8.0
                if px0 + popup_w > pw - 4.0:
                    px0 = r0.x0 - 8.0 - popup_w
                if px0 < 4.0:
                    px0 = 4.0
                if px0 + popup_w > pw - 4.0:
                    px0 = max(4.0, pw - 4.0 - popup_w)
                py0 = r0.y0
                if py0 + popup_h > ph - 4.0:
                    py0 = ph - 4.0 - popup_h
                if py0 < 4.0:
                    py0 = 4.0
                popup_rect = pymupdf.Rect(
                    px0, py0, px0 + popup_w, py0 + popup_h
                )
                annot.set_popup(popup_rect)
                annot.update(opacity=0.20)

        return out_doc.tobytes(garbage=3, deflate=True)
    finally:
        out_doc.close()


# ---------------------------------------------------------------------------
# Public: cached export
# ---------------------------------------------------------------------------

def get_or_build_export(
    run_dir: Path,
    run_info: dict[str, Any],
    fmt: str,
) -> tuple[Path, str, str]:
    fmt = (fmt or "").strip().lower()
    if fmt not in {"html", "pdf"}:
        raise ValueError(f"unsupported export format: {fmt!r}")
    run_dir = Path(run_dir)
    exports_dir = run_dir / "exports"
    cache_path = (
        exports_dir
        / f"audit_report_v{EXPORT_VERSION}_p{documents.PREP_VERSION}.{fmt}"
    )

    source_paths = (
        run_dir / "final.json",
        run_dir / "documents.json",
        run_dir / "documents" / "report_final" / "document.pdf",
        run_dir / "documents" / "supporting_doc" / "document.pdf",
    )
    max_mtime = 0.0
    for source in source_paths:
        try:
            if source.exists():
                mtime = source.stat().st_mtime
                if mtime > max_mtime:
                    max_mtime = mtime
        except OSError:
            pass

    reuse = False
    if cache_path.exists():
        try:
            stat = cache_path.stat()
            if stat.st_size > 0 and stat.st_mtime >= max_mtime:
                reuse = True
        except OSError:
            reuse = False

    if not reuse:
        data = (
            render_html_report(run_dir, run_info)
            if fmt == "html"
            else render_pdf_report(run_dir, run_info)
        )
        exports_dir.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{cache_path.name}.",
            suffix=".tmp",
            dir=str(exports_dir),
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, cache_path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    report_id = ""
    try:
        final_obj = json.loads(
            (run_dir / "final.json").read_text(encoding="utf-8")
        )
        if isinstance(final_obj, dict):
            report_id = str(final_obj.get("report_id") or "")
    except Exception:
        report_id = ""
    if not report_id:
        report_id = str(run_info.get("run_id") or "")
    run_id = str(run_info.get("run_id") or run_dir.name)
    download_name = safe_export_filename(report_id, run_id, fmt)
    media_type = (
        "text/html; charset=utf-8" if fmt == "html" else "application/pdf"
    )
    return cache_path, media_type, download_name
