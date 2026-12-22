from __future__ import annotations

import asyncio
import importlib
import json
import math
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("DIFY_API_KEY", "test-dummy-key")

import pymupdf

app_module = importlib.import_module("ui.app")
from ui import documents, report_export
from ui.storage import RunStorage


CJK_SUMMARY = "評估摘要：營運報告需修訂"
CJK_REPORT_PAGE_1 = (
    "Part A: Reporting Period: 01/01/2026 to 31/12/2026 (營運報告審核)"
)
CJK_REPORT_PAGE_2 = "Part B: Outcome N=47 achieved"


def _run_info(run_id: str = "run-1") -> dict:
    return {
        "run_id": run_id,
        "request_uuid": "550e8400-e29b-41d4-a716-446655440000",
        "attempt": 1,
        "created_at": 1700000000,
    }


def _write_pdf(run_dir: Path, page_texts: list[str]) -> Path:
    doc_dir = run_dir / "documents" / "report_final"
    doc_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = doc_dir / "document.pdf"
    font = pymupdf.Font("cjk")
    doc = pymupdf.open()
    try:
        for text in page_texts:
            page = doc.new_page()
            writer = pymupdf.TextWriter(page.rect)
            writer.append((72, 100), text, font=font, fontsize=12)
            writer.write_text(page)
        doc.save(str(pdf_path))
    finally:
        doc.close()
    return pdf_path


def _write_image_pdf(run_dir: Path, pages: int = 2) -> Path:
    doc_dir = run_dir / "documents" / "report_final"
    doc_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = doc_dir / "document.pdf"

    width, height = 240, 320
    samples = bytearray(width * height * 3)
    offset = 0
    for y in range(height):
        for x in range(width):
            samples[offset] = (x * 7 + y * 3) % 256
            samples[offset + 1] = (x * 2 + y * 9 + (x * y) % 211) % 256
            samples[offset + 2] = (x * 5 + y * 11) % 256
            offset += 3
    pix = pymupdf.Pixmap(
        pymupdf.csRGB, width, height, bytes(samples), False
    )
    png_bytes = pix.tobytes("png")

    doc = pymupdf.open()
    try:
        for _ in range(pages):
            page = doc.new_page(width=595, height=842)
            page.insert_image(page.rect, stream=png_bytes)
        doc.save(str(pdf_path))
    finally:
        doc.close()
    return pdf_path


def _register_report_pdf(run_dir: Path, pdf_path: Path, pages: int) -> None:
    documents.save_manifest(
        run_dir,
        {
            "documents": {
                "report_final": {
                    "role": "report_final",
                    "index": 1,
                    "filename": "report.docx",
                    "original": "documents/report_final/original.docx",
                    "pdf": str(pdf_path.relative_to(run_dir)).replace("\\", "/"),
                    "pages": pages,
                    "status": "ready",
                }
            }
        },
    )


def _write_final(run_dir: Path, final: dict) -> None:
    (run_dir / "final.json").write_text(
        json.dumps(final, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _make_cjk_fixture(run_dir: Path) -> None:
    doc_dir = run_dir / "documents" / "report_final"
    doc_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = doc_dir / "document.pdf"

    font = pymupdf.Font("cjk")
    doc = pymupdf.open()
    try:
        p1 = doc.new_page()
        tw1 = pymupdf.TextWriter(p1.rect)
        tw1.append((72, 100), CJK_REPORT_PAGE_1, font=font, fontsize=12)
        tw1.write_text(p1)

        p2 = doc.new_page()
        tw2 = pymupdf.TextWriter(p2.rect)
        tw2.append((72, 100), CJK_REPORT_PAGE_2, font=font, fontsize=12)
        tw2.write_text(p2)
        doc.save(str(pdf_path))
    finally:
        doc.close()

    _register_report_pdf(run_dir, pdf_path, pages=2)
    _write_final(
        run_dir,
        {
            "report_id": "CJK-2026-0001",
            "overall": {"status": "needs revision"},
            "data": {"iso_output": {"value": "- " + CJK_SUMMARY}},
            "findings": [
                {
                    "check": "A5",
                    "severity": "error",
                    "message": "Reporting period is not a six-month window.",
                    "expected": "01/01/2026 to 30/06/2026",
                    "found": "01/01/2026 to 31/12/2026",
                    "action": "Correct the reporting period.",
                    "quote": "01/01/2026 to 31/12/2026",
                    "evidence": [
                        {
                            "file": "report_final",
                            "section": "Part A: Reporting Period",
                            "quote": "01/01/2026 to 31/12/2026",
                        }
                    ],
                },
                {
                    "check": "F15",
                    "severity": "warning",
                    "message": "Outcome value does not match the target.",
                    "expected": "N=44",
                    "found": "N=47",
                    "action": "Reconcile the outcome count.",
                    "quote": "N=47",
                    "evidence": [
                        {
                            "file": "report_final",
                            "section": "Part B: Outcome",
                            "quote": "N=47",
                        }
                    ],
                },
            ],
        },
    )


async def _asgi_request(
    asgi_app, method: str, path: str, query: str = ""
) -> tuple[int, dict[str, str], bytes]:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "extensions": {},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("ascii"),
        "root_path": "",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    messages: list[dict] = []
    done_ev = asyncio.Event()
    receive_calls = 0

    async def receive() -> dict:
        nonlocal receive_calls
        receive_calls += 1
        if receive_calls == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        await done_ev.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        messages.append(message)
        if message["type"] == "http.response.body" and not message.get(
            "more_body", False
        ):
            done_ev.set()

    await asyncio.wait_for(asgi_app(scope, receive, send), timeout=15)

    start = next(m for m in messages if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"")
        for m in messages
        if m["type"] == "http.response.body"
    )
    headers = {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in start.get("headers", [])
    }
    return int(start["status"]), headers, body


class ReportExportTests(unittest.TestCase):
    def test_canonical_ordering_and_source_count_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            pdf_path = _write_pdf(run_dir, ["Part A: Report", "Part B: Outcomes"])
            _register_report_pdf(run_dir, pdf_path, pages=2)
            _write_final(
                run_dir,
                {
                    "report_id": "DEMO-2026-0001",
                    "overall": {"status": "needs revision"},
                    "findings": [
                        {
                            "check": "F10",
                            "severity": "warning",
                            "message": "Broken link.",
                            "expected": "HTTP 2xx",
                            "found": "HTTP 404",
                            "action": "Fix the URL.",
                            "quote": "https://example.test/broken",
                            "evidence": [
                                {"file": "report_final", "section": "Links"}
                            ],
                        },
                        {
                            "check": "A14",
                            "severity": "error",
                            "message": "Future plan detected.",
                            "expected": "Past period activity",
                            "found": "Future activity",
                            "action": "Remove future plan.",
                            "quote": "planned activity",
                            "evidence": [
                                {"file": "report_final", "section": "Part A"}
                            ],
                        },
                        {
                            "check": "A5",
                            "severity": "error",
                            "message": "Reporting period mismatch.",
                            "expected": None,
                            "found": "",
                            "action": None,
                            "corrective_action": "",
                            "quote": "01/01/2026 to 31/12/2026",
                            "evidence": [
                                {"file": "report_final", "section": "Part A"}
                            ],
                        },
                        {
                            "check": "B7",
                            "severity": "warning",
                            "message": "Unlocated narrative issue.",
                            "expected": "Specific wording",
                            "found": "Generic wording",
                            "action": "Clarify the narrative.",
                            "quote": "phrase not present in the report",
                            "evidence": [
                                {"file": "report_final", "section": "Part B"}
                            ],
                        },
                        {
                            "check": "F15",
                            "severity": "error",
                            "message": "Supporting photo mismatch.",
                            "expected": "N=44",
                            "found": "N=47",
                            "action": "Replace the photo.",
                            "quote": "support photo",
                            "evidence": [
                                {
                                    "file": "supporting_doc",
                                    "section": "Supporting Schedule",
                                }
                            ],
                        },
                        {
                            "check": "C6",
                            "severity": "warning",
                            "message": "Proposal comment issue.",
                            "expected": "Current comment",
                            "found": "Outdated comment",
                            "action": "Update the comment.",
                            "quote": "proposal commentary",
                            "evidence": [
                                {"file": "proposal", "section": "Part C"}
                            ],
                        },
                        {
                            "check": "G1",
                            "severity": "info",
                            "message": "History note.",
                            "expected": "Previous note",
                            "found": "Changed note",
                            "action": "Note the change.",
                            "quote": "history note",
                            "evidence": [
                                {"file": "history", "section": "Previous Report"}
                            ],
                        },
                    ],
                },
            )
            prep = {
                "role": "report_final",
                "index": 1,
                "version": documents.PREP_VERSION,
                "pages": 2,
                "findings": [
                    {
                        "finding_index": 0,
                        "check": "F10",
                        "severity": "warning",
                        "page": 1,
                        "rects": [[0.1, 0.1, 0.4, 0.15]],
                        "match_status": "exact",
                        "highlight_mode": "line",
                        "matched_text": "https://example.test/broken",
                    },
                    {
                        "finding_index": 1,
                        "check": "A14",
                        "severity": "error",
                        "page": 1,
                        "rects": [[0.1, 0.2, 0.3, 0.25]],
                        "match_status": "exact",
                        "highlight_mode": "line",
                        "matched_text": "planned activity",
                    },
                    {
                        "finding_index": 2,
                        "check": "A5",
                        "severity": "error",
                        "page": 2,
                        "rects": [[0.1, 0.1, 0.3, 0.15]],
                        "match_status": "exact",
                        "highlight_mode": "line",
                        "matched_text": "01/01/2026 to 31/12/2026",
                    },
                    {
                        "finding_index": 3,
                        "check": "B7",
                        "severity": "warning",
                        "page": None,
                        "rects": [],
                        "match_status": "not_found",
                        "highlight_mode": "line",
                        "matched_text": "",
                    },
                ],
                "headings": [],
            }

            with mock.patch.object(
                documents, "prepare_document", return_value=prep
            ) as prepare_mock:
                model = report_export.build_export_model(
                    run_dir, _run_info()
                )
                prepare_mock.assert_called_once_with(
                    run_dir, "report_final", 1
                )

            ordered = model["findings"]
            self.assertEqual(
                [f["badge_id"] for f in ordered],
                ["#01", "#02", "#03", "#04", "#05", "#06", "#07"],
            )
            self.assertEqual(
                [
                    (f["badge_id"], f["check"], f["severity"])
                    for f in ordered
                ],
                [
                    ("#01", "A5", "error"),
                    ("#02", "A14", "error"),
                    ("#03", "F15", "error"),
                    ("#04", "B7", "warning"),
                    ("#05", "C6", "warning"),
                    ("#06", "F10", "warning"),
                    ("#07", "G1", "info"),
                ],
            )
            a5 = ordered[0]
            self.assertEqual(a5["expected"], "—")
            self.assertEqual(a5["found"], "—")
            self.assertEqual(a5["action"], "—")
            self.assertEqual(a5["primary_page"], 2)
            self.assertTrue(a5["is_located_on_report"])

            self.assertEqual(
                [f["check"] for f in model["located_findings"]],
                ["A5", "A14", "F10"],
            )
            self.assertEqual(
                [
                    f["check"]
                    for f in model["other_or_unlocated_findings"]
                ],
                ["F15", "B7", "C6", "G1"],
            )

            c6 = next(f for f in ordered if f["check"] == "C6")
            self.assertFalse(c6["is_located_on_report"])
            self.assertEqual(c6["occurrences"], [])
            self.assertEqual(c6["source_bucket"], "proposal")

            self.assertEqual(
                model["source_counts"],
                {
                    "report_located": 3,
                    "report_unlocated": 1,
                    "supporting_doc": 1,
                    "proposal": 1,
                    "history": 1,
                    "other": 0,
                },
            )
            self.assertEqual(sum(model["source_counts"].values()), 7)
            self.assertEqual(model["total_findings"], 7)

        self.assertEqual(
            report_export.safe_export_filename(
                "DEMO/2026:01*", "run-1", "pdf"
            ),
            "DEMO_2026_01_audit_report.pdf",
        )

    def test_html_offline_overlays_overlap_tabs_and_print_styles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            pdf_path = _write_pdf(run_dir, ["Part A: Basic Information"])
            _register_report_pdf(run_dir, pdf_path, pages=1)
            _write_final(
                run_dir,
                {
                    "report_id": "OVERLAY-2026-0001",
                    "overall": {"status": "needs revision"},
                    "findings": [
                        {
                            "check": "B7",
                            "severity": "warning",
                            "message": "Inner warning.",
                            "expected": "Specific",
                            "found": "Generic",
                            "action": "Clarify",
                            "quote": "inner cell quote",
                            "evidence": [
                                {"file": "report_final", "section": "Part A"}
                            ],
                        },
                        {
                            "check": "A5",
                            "severity": "error",
                            "message": "Large section error.",
                            "expected": "Six months",
                            "found": "Twelve months",
                            "action": "Correct period",
                            "quote": (
                                "dangerous </script><script>alert(1)</script>"
                            ),
                            "evidence": [
                                {"file": "report_final", "section": "Part A"}
                            ],
                        },
                    ],
                },
            )
            prep = {
                "role": "report_final",
                "index": 1,
                "version": documents.PREP_VERSION,
                "pages": 1,
                "findings": [
                    {
                        "finding_index": 0,
                        "check": "B7",
                        "severity": "warning",
                        "page": 1,
                        "rects": [[0.15, 0.20, 0.45, 0.26]],
                        "value_rects": [[0.20, 0.21, 0.32, 0.25]],
                        "match_status": "cell",
                        "highlight_mode": "cell",
                        "matched_text": "inner",
                    },
                    {
                        "finding_index": 1,
                        "check": "A5",
                        "severity": "error",
                        "page": 1,
                        "rects": [[0.05, 0.10, 0.90, 0.55]],
                        "match_status": "section",
                        "highlight_mode": "section",
                        "matched_text": "section",
                    },
                ],
                "headings": [],
            }

            with mock.patch.object(
                documents, "prepare_document", return_value=prep
            ):
                html_bytes = report_export.render_html_report(
                    run_dir, _run_info()
                )
            html_text = html_bytes.decode("utf-8")

            self.assertIsNone(
                re.search(
                    r"<(?:script|link)\b[^>]*(?:src|href)=[\"']https?://",
                    html_text,
                    re.I,
                )
            )
            self.assertRegex(
                html_text,
                r'<div class="report-page-stage" style="aspect-ratio:',
            )

            hits = re.findall(
                r'<button\b[^>]*class="hl-hit[^"]*"[^>]*>',
                html_text,
            )
            self.assertEqual(len(hits), 2)
            hit_by_badge: dict[str, str] = {}
            for tag in hits:
                badge = re.search(r'data-badge="([^"]+)"', tag)
                style = re.search(r'style="([^"]+)"', tag)
                overlaps = re.search(r'data-overlaps="([^"]+)"', tag)
                self.assertIsNotNone(badge)
                self.assertIsNotNone(style)
                self.assertIsNotNone(overlaps)
                hit_by_badge[badge.group(1)] = style.group(1)
                self.assertEqual(overlaps.group(1), "#01,#02")

            self.assertIn("left:5.0000%", hit_by_badge["#01"])
            self.assertIn("top:10.0000%", hit_by_badge["#01"])
            self.assertIn("width:85.0000%", hit_by_badge["#01"])
            self.assertIn("height:45.0000%", hit_by_badge["#01"])
            self.assertIn("left:15.0000%", hit_by_badge["#02"])
            self.assertIn("top:20.0000%", hit_by_badge["#02"])
            self.assertIn("width:30.0000%", hit_by_badge["#02"])
            self.assertIn("height:6.0000%", hit_by_badge["#02"])

            z01 = int(
                re.search(r"z-index:(\d+)", hit_by_badge["#01"]).group(1)
            )
            z02 = int(
                re.search(r"z-index:(\d+)", hit_by_badge["#02"]).group(1)
            )
            self.assertGreater(z02, z01)

            values = re.findall(
                r'<span class="hl-value[^"]*"[^>]*>', html_text
            )
            self.assertEqual(len(values), 1)
            self.assertIn("sev-warning", values[0])
            value_style = re.search(r'style="([^"]+)"', values[0]).group(1)
            self.assertIn("left:20.0000%", value_style)
            self.assertIn("top:21.0000%", value_style)
            self.assertIn("width:12.0000%", value_style)
            self.assertIn("height:4.0000%", value_style)

            self.assertIn("HOVER_OPEN_MS = 140", html_text)
            self.assertIn("HOVER_CLOSE_MS = 180", html_text)
            self.assertIn("Escape", html_text)
            self.assertIn('role="tablist"', html_text)
            self.assertIn("overscroll-behavior: contain", html_text)
            self.assertIn("@media print", html_text)
            self.assertIn("print-color-adjust: exact", html_text)
            self.assertIn("break-inside: avoid", html_text)
            self.assertIn(
                ".findings-schedule > .findings-schedule-body "
                "{ display: block !important; }",
                html_text,
            )
            self.assertIn("function openDialog(trigger, pin, preferredBadge)", html_text)
            self.assertIn("activeOverlaps[0]", html_text)
            self.assertIn("object-fit: fill", html_text)
            self.assertIn("badge-inside", html_text)

            open_tag = (
                '<script id="findings-data" type="application/json">'
            )
            start = html_text.index(open_tag) + len(open_tag)
            end = html_text.index("</script>\n<script>\n", start)
            data_block = html_text[start:end]
            self.assertNotIn("</script>", data_block.lower())
            parsed = json.loads(data_block)
            self.assertIn("#01", parsed)
            self.assertIn(
                "</script><script>alert(1)</script>",
                parsed["#01"]["quote"],
            )

    def test_html_dpi_stepdown_notice_renders_when_budget_exceeded(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            pdf_path = _write_image_pdf(run_dir, pages=2)
            _register_report_pdf(run_dir, pdf_path, pages=2)
            _write_final(
                run_dir,
                {
                    "report_id": "DPI-2026-0001",
                    "overall": {"status": "ok"},
                    "findings": [],
                },
            )

            html_bytes = report_export.render_html_report(
                run_dir, _run_info(), max_image_bytes=40_000
            )
            html_text = html_bytes.decode("utf-8")

            self.assertIn('class="dpi-notice"', html_text)
            notice_match = re.search(
                r'<div class="dpi-notice"[^>]*>(.*?)</div>',
                html_text,
                re.S,
            )
            self.assertIsNotNone(notice_match)
            notice_text = notice_match.group(1)
            self.assertTrue(
                "stepped down from 150 DPI" in notice_text
                or "Rendered at" in notice_text,
                notice_text,
            )
            dpi_match = re.search(r"(?:to|at) (\d+) DPI", notice_text)
            self.assertIsNotNone(dpi_match)
            chosen_dpi = int(dpi_match.group(1))
            self.assertIn(chosen_dpi, (120, 96))
            self.assertLess(chosen_dpi, 150)

            img_match = re.search(
                r'<img class="report-page-img"[^>]*\bwidth="(\d+)"\s+'
                r'height="(\d+)"',
                html_text,
            )
            self.assertIsNotNone(img_match)
            width_px = int(img_match.group(1))
            expected_150_width = math.ceil(595 * 150 / 72)
            self.assertLess(width_px, expected_150_width)
            self.assertLessEqual(
                abs(width_px - 595 * chosen_dpi / 72), 1.0
            )

    def test_pdf_annotations_links_and_annotated_page_text_selectability(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _make_cjk_fixture(run_dir)

            pdf_bytes = report_export.render_pdf_report(
                run_dir, _run_info()
            )
            self.assertTrue(pdf_bytes.startswith(b"%PDF-"))

            doc = pymupdf.open("pdf", pdf_bytes)
            try:
                self.assertGreaterEqual(doc.page_count, 3)
                cover_count = doc.page_count - 2
                self.assertGreaterEqual(cover_count, 1)

                cover_texts: list[str] = []
                for idx in range(cover_count):
                    cover_page = doc[idx]
                    cover_texts.append(cover_page.get_text())
                cover_text = "\n".join(cover_texts)
                self.assertIn("評估摘要", cover_text)
                self.assertIn(CJK_SUMMARY, cover_text)

                link_targets: list[int] = []
                for idx in range(cover_count):
                    cover_page = doc[idx]
                    for link in list(cover_page.get_links() or []):
                        if link.get("kind") == pymupdf.LINK_GOTO:
                            link_targets.append(link.get("page"))
                self.assertGreaterEqual(len(link_targets), 2)
                self.assertIn(cover_count, link_targets)
                self.assertIn(cover_count + 1, link_targets)

                p1 = doc[cover_count]
                p1_text = p1.get_text()
                self.assertIn("01/01/2026 to 31/12/2026", p1_text)
                self.assertGreaterEqual(
                    len(p1.search_for("01/01/2026")), 1
                )
                self.assertIn("營運", p1_text)

                annots = list(p1.annots() or [])
                self.assertGreaterEqual(len(annots), 1)
                words = p1.get_text("words")
                for annot in annots:
                    self.assertEqual(annot.type, (8, "Highlight"))
                    content = annot.info.get("content", "")
                    for label in (
                        "Failed reason:",
                        "Expected:",
                        "Found:",
                        "Action:",
                    ):
                        self.assertIn(label, content)
                    intersecting = [
                        word
                        for word in words
                        if pymupdf.Rect(word[:4]).intersects(annot.rect)
                    ]
                    self.assertTrue(intersecting)
                    self.assertTrue(
                        any(
                            "01/01/2026" in word[4]
                            or "31/12/2026" in word[4]
                            for word in intersecting
                        )
                    )
            finally:
                doc.close()

    def test_pdf_vector_fallback_when_story_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _make_cjk_fixture(run_dir)

            pdf_bytes = report_export.render_pdf_report(
                run_dir, _run_info(), _force_vector_fallback=True
            )
            self.assertTrue(pdf_bytes.startswith(b"%PDF-"))

            doc = pymupdf.open("pdf", pdf_bytes)
            try:
                self.assertGreaterEqual(doc.page_count, 3)
                cover_count = doc.page_count - 2

                cover_texts: list[str] = []
                link_targets: list[int] = []
                for idx in range(cover_count):
                    cover_page = doc[idx]
                    cover_texts.append(cover_page.get_text())
                    for link in list(cover_page.get_links() or []):
                        if link.get("kind") == pymupdf.LINK_GOTO:
                            link_targets.append(link.get("page"))
                self.assertIn("評估摘要", "\n".join(cover_texts))
                self.assertGreaterEqual(len(link_targets), 1)
                self.assertTrue(
                    any(target >= cover_count for target in link_targets)
                )

                p1 = doc[cover_count]
                self.assertIn(
                    "01/01/2026 to 31/12/2026", p1.get_text()
                )
                annots = list(p1.annots() or [])
                self.assertGreaterEqual(len(annots), 1)
                for annot in annots:
                    self.assertEqual(annot.type, (8, "Highlight"))
                    self.assertIn(
                        "Failed reason:",
                        annot.info.get("content", ""),
                    )
            finally:
                doc.close()

    def test_export_graceful_without_report_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _write_final(
                run_dir,
                {
                    "report_id": "NO-PDF-2026-0001",
                    "overall": {"status": "needs revision"},
                    "kpi_results": [],
                    "milestone_results": [],
                    "coverage": {"not_verified": []},
                    "findings": [
                        {
                            "check": "A5",
                            "severity": "error",
                            "message": "Reporting period mismatch.",
                            "expected": "Six months",
                            "found": "Twelve months",
                            "action": "Correct period",
                            "evidence": [
                                {
                                    "file": "report_final",
                                    "section": "Part A",
                                }
                            ],
                        },
                        {
                            "check": "F15",
                            "severity": "warning",
                            "message": "Outcome mismatch.",
                            "expected": "N=44",
                            "found": "N=47",
                            "action": "Reconcile count",
                            "evidence": [
                                {
                                    "file": "supporting_doc",
                                    "section": "Supporting",
                                }
                            ],
                        },
                    ],
                },
            )

            html_text = report_export.render_html_report(
                run_dir, _run_info()
            ).decode("utf-8")
            self.assertIn("unavailable", html_text)
            other_match = re.search(
                r'<section[^>]*id="other-findings"[^>]*>(.*?)</section>',
                html_text,
                re.S,
            )
            self.assertIsNotNone(other_match)
            other_html = other_match.group(1)
            self.assertIn("A5", other_html)
            self.assertIn("F15", other_html)
            self.assertIn("#01", other_html)
            self.assertIn("#02", other_html)

            pdf_bytes = report_export.render_pdf_report(
                run_dir, _run_info()
            )
            self.assertTrue(pdf_bytes.startswith(b"%PDF-"))

            doc = pymupdf.open("pdf", pdf_bytes)
            try:
                page_texts: list[str] = []
                for idx in range(doc.page_count):
                    page = doc[idx]
                    page_texts.append(page.get_text())
                pdf_text = "\n".join(page_texts)
            finally:
                doc.close()
            self.assertIn("unavailable", pdf_text)
            self.assertIn("A5", pdf_text)
            self.assertIn("F15", pdf_text)

    def test_asgi_export_endpoint_statuses_headers_and_caching(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = RunStorage(Path(tmp))
            completed = "run-completed"
            active = "run-active"
            failed = "run-failed"

            storage.create_run(
                completed, request_uuid="req-1", attempt=1
            )
            storage.update(completed, status="completed")
            storage.save_final(
                completed,
                {
                    "report_id": "DEMO-2026-0001",
                    "overall": {"status": "needs revision"},
                    "findings": [
                        {
                            "check": "A5",
                            "severity": "error",
                            "message": "Reporting period mismatch.",
                            "expected": "Six months",
                            "found": "Twelve months",
                            "action": "Correct period",
                        },
                        {
                            "check": "F15",
                            "severity": "warning",
                            "message": "Outcome mismatch.",
                            "expected": "N=44",
                            "found": "N=47",
                            "action": "Reconcile count",
                        },
                    ],
                },
            )
            storage.create_run(
                active, request_uuid="req-2", attempt=1
            )
            storage.update(active, status="running")
            storage.create_run(
                failed, request_uuid="req-3", attempt=1
            )
            storage.update(failed, status="failed", detail="boom")

            with mock.patch.object(app_module, "storage", storage):
                status, headers, body = asyncio.run(
                    _asgi_request(
                        app_module.app,
                        "GET",
                        f"/api/runs/{completed}/export",
                        "format=html",
                    )
                )
                self.assertEqual(status, 200)
                self.assertIn(
                    "text/html", headers.get("content-type", "")
                )
                self.assertIn(
                    "DEMO-2026-0001_audit_report.html",
                    headers.get("content-disposition", ""),
                )
                self.assertTrue(body)

                status, headers, body = asyncio.run(
                    _asgi_request(
                        app_module.app,
                        "GET",
                        f"/api/runs/{completed}/export",
                        "format=pdf",
                    )
                )
                self.assertEqual(status, 200)
                self.assertIn(
                    "application/pdf", headers.get("content-type", "")
                )
                self.assertTrue(body.startswith(b"%PDF-"))
                self.assertIn(
                    "DEMO-2026-0001_audit_report.pdf",
                    headers.get("content-disposition", ""),
                )

                cache_path = (
                    Path(tmp)
                    / completed
                    / "exports"
                    / (
                        f"audit_report_v{report_export.EXPORT_VERSION}_"
                        f"p{documents.PREP_VERSION}.pdf"
                    )
                )
                self.assertTrue(cache_path.is_file())
                mtime_before = cache_path.stat().st_mtime_ns

                with mock.patch.object(
                    report_export,
                    "render_pdf_report",
                    side_effect=AssertionError(
                        "PDF export cache was not reused"
                    ),
                ):
                    status, headers, body = asyncio.run(
                        _asgi_request(
                            app_module.app,
                            "GET",
                            f"/api/runs/{completed}/export",
                            "format=pdf",
                        )
                    )
                self.assertEqual(status, 200)
                self.assertTrue(body.startswith(b"%PDF-"))
                self.assertEqual(
                    cache_path.stat().st_mtime_ns, mtime_before
                )

                status, _headers, _body = asyncio.run(
                    _asgi_request(
                        app_module.app,
                        "GET",
                        f"/api/runs/{completed}/export",
                        "format=docx",
                    )
                )
                self.assertEqual(status, 400)

                status, _headers, _body = asyncio.run(
                    _asgi_request(
                        app_module.app,
                        "GET",
                        "/api/runs/nonexistent/export",
                        "format=pdf",
                    )
                )
                self.assertEqual(status, 404)

                status, _headers, _body = asyncio.run(
                    _asgi_request(
                        app_module.app,
                        "GET",
                        f"/api/runs/{active}/export",
                        "format=pdf",
                    )
                )
                self.assertEqual(status, 409)

                status, _headers, _body = asyncio.run(
                    _asgi_request(
                        app_module.app,
                        "GET",
                        f"/api/runs/{failed}/export",
                        "format=html",
                    )
                )
                self.assertEqual(status, 409)

    def test_portal_index_and_live_popover_assets(self) -> None:
        status, _headers, body = asyncio.run(
            _asgi_request(app_module.app, "GET", "/")
        )
        self.assertEqual(status, 200)
        html_text = body.decode("utf-8")
        for marker in (
            'id="export-html-btn"',
            'id="export-pdf-btn"',
            'id="export-error"',
            'id="live-finding-dialog"',
            "/static/app.js?v=",
        ):
            self.assertIn(marker, html_text)

        popover_path = (
            ROOT / "src" / "ui" / "static" / "finding_popover.js"
        )
        self.assertTrue(popover_path.is_file())
        popover_text = popover_path.read_text(encoding="utf-8")
        self.assertIn("export function createFindingPopover", popover_text)
        self.assertIn("HOVER_OPEN_MS = 140", popover_text)
        self.assertIn("HOVER_CLOSE_MS = 180", popover_text)
        self.assertTrue(
            'role="tablist"' in popover_text
            or "setAttribute('role', 'tab')" in popover_text
            or "aria-selected" in popover_text
        )

    def test_supporting_doc_appended_in_html_and_pdf_with_highlights_and_links(
        self,
    ) -> None:
        def _write_role_pdf(
            run_dir: Path, role: str, page_texts: list[str]
        ) -> Path:
            doc_dir = run_dir / "documents" / role
            doc_dir.mkdir(parents=True, exist_ok=True)
            pdf_path = doc_dir / "document.pdf"
            font = pymupdf.Font("cjk")
            doc = pymupdf.open()
            try:
                for text in page_texts:
                    page = doc.new_page()
                    writer = pymupdf.TextWriter(page.rect)
                    writer.append((72, 100), text, font=font, fontsize=12)
                    writer.write_text(page)
                doc.save(str(pdf_path))
            finally:
                doc.close()
            return pdf_path

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            rep_pdf = _write_role_pdf(run_dir, "report_final", [CJK_REPORT_PAGE_1])
            sup_pdf = _write_role_pdf(
                run_dir,
                "supporting_doc",
                [
                    "Supporting Evidence Cover: Receipt #101",
                    "Attendance Schedule: N=44 (出席紀錄)",
                ],
            )
            prop_pdf = _write_role_pdf(
                run_dir,
                "proposal",
                ["CONFIDENTIAL PROPOSAL SECRET TOKEN XYZ"],
            )
            documents.save_manifest(
                run_dir,
                {
                    "documents": {
                        "report_final": {
                            "role": "report_final",
                            "index": 1,
                            "filename": "report.docx",
                            "original": "documents/report_final/original.docx",
                            "pdf": str(rep_pdf.relative_to(run_dir)).replace(
                                "\\", "/"
                            ),
                            "pages": 1,
                            "status": "ready",
                        },
                        "supporting_doc": {
                            "role": "supporting_doc",
                            "index": 2,
                            "filename": "supporting_evidence.pdf",
                            "original": "documents/supporting_doc/document.pdf",
                            "pdf": str(sup_pdf.relative_to(run_dir)).replace(
                                "\\", "/"
                            ),
                            "pages": 2,
                            "status": "ready",
                        },
                        "proposal": {
                            "role": "proposal",
                            "index": 3,
                            "filename": "proposal.pdf",
                            "original": "documents/proposal/document.pdf",
                            "pdf": str(prop_pdf.relative_to(run_dir)).replace(
                                "\\", "/"
                            ),
                            "pages": 1,
                            "status": "ready",
                        },
                    }
                },
            )
            _write_final(
                run_dir,
                {
                    "report_id": "SUP-2026-0001",
                    "overall": {"status": "fail"},
                    "data": {
                        "iso_output": {"value": f"**Summary**\n- {CJK_SUMMARY}"}
                    },
                    "findings": [
                        {
                            "check": "A5",
                            "severity": "error",
                            "section": "Part A",
                            "quote": "Reporting Period: 01/01/2026 to 31/12/2026",
                            "message": "Period mismatch across report and support.",
                            "expected": "Six months",
                            "found": "Twelve months",
                            "action": "Align reporting period",
                            "evidence": [
                                {
                                    "file": "report_final",
                                    "section": "Part A",
                                    "quote": "Reporting Period: 01/01/2026 to 31/12/2026",
                                },
                                {
                                    "file": "supporting_doc",
                                    "section": "Supporting",
                                    "quote": "Supporting Evidence Cover: Receipt #101",
                                },
                            ],
                        },
                        {
                            "check": "F15",
                            "severity": "warning",
                            "section": "Supporting",
                            "quote": "Attendance Schedule: N=44",
                            "message": "Attendance total differs from report.",
                            "expected": "N=47",
                            "found": "N=44",
                            "action": "Reconcile attendance schedule",
                            "evidence": [
                                {
                                    "file": "supporting_doc",
                                    "section": "Supporting",
                                    "quote": "Attendance Schedule: N=44",
                                }
                            ],
                        },
                        {
                            "check": "C6",
                            "severity": "warning",
                            "section": "Proposal",
                            "quote": "CONFIDENTIAL PROPOSAL SECRET TOKEN XYZ",
                            "message": "Proposal reference note.",
                            "expected": "Consistent target",
                            "found": "Different target",
                            "action": "Review proposal reference",
                            "evidence": [
                                {
                                    "file": "proposal",
                                    "section": "Proposal",
                                    "quote": "CONFIDENTIAL PROPOSAL SECRET TOKEN XYZ",
                                }
                            ],
                        },
                    ],
                },
            )

            model = report_export.build_export_model(run_dir, _run_info("sup-1"))
            self.assertTrue(model["support_present"])
            self.assertTrue(model["support_pdf_available"])
            self.assertEqual(model["support_filename"], "supporting_evidence.pdf")
            self.assertEqual(model["support_page_count"], 2)
            self.assertEqual(model["support_located_count"], 2)
            self.assertEqual(
                set(model["source_counts"].keys()),
                {
                    "report_located",
                    "report_unlocated",
                    "supporting_doc",
                    "proposal",
                    "history",
                    "other",
                },
            )

            by_check = {f["check"]: f for f in model["findings"]}
            self.assertTrue(by_check["A5"]["is_located_on_report"])
            self.assertTrue(by_check["A5"]["is_located_on_support"])
            self.assertEqual(by_check["A5"]["primary_doc_role"], "report_final")
            self.assertFalse(by_check["F15"]["is_located_on_report"])
            self.assertTrue(by_check["F15"]["is_located_on_support"])
            self.assertEqual(by_check["F15"]["primary_doc_role"], "supporting_doc")
            self.assertEqual(by_check["F15"]["primary_page"], 2)

            # Overlap z-index grouping must keep report p.1 and support p.1 separate
            rep_occ_p1 = by_check["A5"]["report_occurrences"][0]
            sup_occ_p1 = by_check["A5"]["support_occurrences"][0]
            self.assertEqual(rep_occ_p1["page"], 1)
            self.assertEqual(sup_occ_p1["page"], 1)
            self.assertNotEqual(rep_occ_p1["doc_role"], sup_occ_p1["doc_role"])
            self.assertEqual(rep_occ_p1["z_index"], 20)
            self.assertEqual(sup_occ_p1["z_index"], 20)
            self.assertEqual(rep_occ_p1["overlap_badge_ids"], [by_check["A5"]["badge_id"]])
            self.assertEqual(sup_occ_p1["overlap_badge_ids"], [by_check["A5"]["badge_id"]])

            # Proposal remains in Other & Unlocated (confidential pages never rendered)
            other_checks = {
                f["check"] for f in model["other_or_unlocated_findings"]
            }
            self.assertEqual(other_checks, {"C6"})

            # HTML checks
            html_bytes = report_export.render_html_report(
                run_dir, _run_info("sup-1")
            )
            html_text = html_bytes.decode("utf-8")
            for marker in (
                'id="support-pages"',
                "3. Supporting Document — Highlighted Pages",
                'id="page-sup-1"',
                'id="page-sup-2"',
                "supporting_evidence.pdf",
                "Sup p. 1",
                "Sup p. 2",
                "Supporting Doc · Page 1",
                "Supporting Doc · Page 2",
            ):
                self.assertIn(marker, html_text)
            self.assertNotIn("alt=\"Proposal", html_text)
            self.assertNotIn("<script src=", html_text.lower())
            self.assertNotIn("<link ", html_text.lower())

            # PDF checks (primary Story renderer + vector fallback parity)
            for force_fallback in (False, True):
                pdf_bytes = report_export.render_pdf_report(
                    run_dir,
                    _run_info("sup-1"),
                    _force_vector_fallback=force_fallback,
                )
                doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
                try:
                    toc = doc.get_toc()
                    toc_titles = [entry[1] for entry in toc]
                    self.assertIn("Assessment Summary", toc_titles)
                    self.assertIn("Current Report", toc_titles)
                    self.assertIn("Supporting Document", toc_titles)
                    toc_pages = {entry[1]: entry[2] for entry in toc}
                    rep_start_idx = toc_pages["Current Report"] - 1
                    sup_start_idx = toc_pages["Supporting Document"] - 1
                    self.assertEqual(sup_start_idx, rep_start_idx + 1)
                    self.assertEqual(doc.page_count, sup_start_idx + 2)

                    # Cover LINK_GOTO links target both Current Report and Supporting Document
                    goto_pages: set[int] = set()
                    for cover_idx in range(rep_start_idx):
                        cover_page = doc[cover_idx]
                        for link in cover_page.get_links():
                            if link.get("kind") == pymupdf.LINK_GOTO:
                                goto_pages.add(int(link["page"]))
                    self.assertIn(rep_start_idx, goto_pages)
                    self.assertIn(sup_start_idx + 1, goto_pages)

                    # Report page 1: selectable text + Highlight annot
                    rep_page = doc[rep_start_idx]
                    self.assertIn(
                        "Reporting Period: 01/01/2026 to 31/12/2026",
                        rep_page.get_text(),
                    )
                    rep_annots = list(rep_page.annots() or [])
                    self.assertTrue(
                        any(a.type == (8, "Highlight") for a in rep_annots)
                    )

                    # Supporting pages: selectable text (including CJK) + Highlight annots
                    sup_p1 = doc[sup_start_idx]
                    self.assertIn("Receipt #101", sup_p1.get_text())
                    sup_p1_annots = [
                        a
                        for a in (sup_p1.annots() or [])
                        if a.type == (8, "Highlight")
                    ]
                    self.assertTrue(sup_p1_annots)
                    self.assertIn(
                        "Supporting document", sup_p1_annots[0].info.get("subject", "")
                    )

                    sup_p2 = doc[sup_start_idx + 1]
                    sup_p2_text = sup_p2.get_text()
                    self.assertIn("Attendance Schedule: N=44", sup_p2_text)
                    self.assertIn("出席紀錄", sup_p2_text)
                    sup_p2_annots = [
                        a
                        for a in (sup_p2.annots() or [])
                        if a.type == (8, "Highlight")
                    ]
                    self.assertTrue(sup_p2_annots)
                    info2 = sup_p2_annots[0].info
                    self.assertIn(
                        "Supporting document", info2.get("subject", "")
                    )
                    content2 = info2.get("content", "")
                    for label in (
                        "Failed reason:",
                        "Expected:",
                        "Found:",
                        "Action:",
                    ):
                        self.assertIn(label, content2)

                    # Proposal text must NOT be appended as a page
                    full_text = "".join(doc[i].get_text() for i in range(rep_start_idx, doc.page_count))
                    self.assertNotIn("CONFIDENTIAL PROPOSAL SECRET TOKEN XYZ", full_text)
                finally:
                    doc.close()

    def test_supporting_doc_shared_dpi_budget_triggers_stepdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            rep_pdf = _write_pdf(run_dir, ["Light Current Report Page 1"])
            # Build a noisy photo-heavy supporting_doc PDF
            sup_dir = run_dir / "documents" / "supporting_doc"
            sup_dir.mkdir(parents=True, exist_ok=True)
            sup_pdf = sup_dir / "document.pdf"
            width, height = 240, 320
            samples = bytearray(width * height * 3)
            offset = 0
            for y in range(height):
                for x in range(width):
                    samples[offset] = (x * 7 + y * 3) % 256
                    samples[offset + 1] = (x * 2 + y * 9 + (x * y) % 211) % 256
                    samples[offset + 2] = (x * 5 + y * 11) % 256
                    offset += 3
            pix = pymupdf.Pixmap(pymupdf.csRGB, width, height, bytes(samples), False)
            png_bytes = pix.tobytes("png")
            sdoc = pymupdf.open()
            try:
                for _ in range(2):
                    sp = sdoc.new_page(width=595, height=842)
                    sp.insert_image(sp.rect, stream=png_bytes)
                sdoc.save(str(sup_pdf))
            finally:
                sdoc.close()

            documents.save_manifest(
                run_dir,
                {
                    "documents": {
                        "report_final": {
                            "role": "report_final",
                            "index": 1,
                            "filename": "report.docx",
                            "original": "documents/report_final/original.docx",
                            "pdf": str(rep_pdf.relative_to(run_dir)).replace(
                                "\\", "/"
                            ),
                            "pages": 1,
                            "status": "ready",
                        },
                        "supporting_doc": {
                            "role": "supporting_doc",
                            "index": 2,
                            "filename": "photos.pdf",
                            "original": "documents/supporting_doc/document.pdf",
                            "pdf": str(sup_pdf.relative_to(run_dir)).replace(
                                "\\", "/"
                            ),
                            "pages": 2,
                            "status": "ready",
                        },
                    }
                },
            )
            _write_final(
                run_dir,
                {
                    "report_id": "DPI-SUP-1",
                    "overall": {"status": "pass"},
                    "findings": [],
                },
            )

            html_bytes = report_export.render_html_report(
                run_dir, _run_info("dpi-sup-1"), max_image_bytes=40_000
            )
            html_text = html_bytes.decode("utf-8")
            self.assertIn('class="dpi-notice"', html_text)
            self.assertIn("stepped down from 150 DPI", html_text)
            self.assertIn('id="support-pages"', html_text)


if __name__ == "__main__":
    unittest.main()
