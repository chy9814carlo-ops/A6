from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pymupdf

from ui import documents

SAMPLE_RUN = Path(
    r"C:\Users\User1\Desktop\project\A6\UI\runs\1796289069-b30ec8e0"
)
SAMPLE_RUN_B = Path(
    r"C:\Users\User1\Desktop\project\A6\UI\runs\1796288042-f8181fec"
)
SAMPLE_RUN_4E = Path(
    r"C:\Users\User1\Desktop\project\A6\UI\runs\1796362608-6f7c02e8"
)
RUN_PROJECT_A_CURRENT = Path(
    r"C:\Users\User1\Desktop\project\A6\UI\runs\1796376097-6ca72cff"
)
RUN_PROJECT_B_2C5BBAD8 = Path(
    r"C:\Users\User1\Desktop\project\A6\UI\runs\1796376572-9c98cd48"
)


def _prep(role: str) -> dict:
    return documents.prepare_document(SAMPLE_RUN, role, 1)


def _finding(prep: dict, check: str) -> dict:
    for item in prep.get("findings") or []:
        if item.get("check") == check:
            return item
    raise AssertionError("finding %s not found" % check)


class SampleRunLocatorTests(unittest.TestCase):
    def setUp(self) -> None:
        if not SAMPLE_RUN.exists():
            self.skipTest("Sample run A unavailable")

    def test_f15_report_uses_sentence_and_exact_value(self) -> None:
        location = _finding(_prep("report_final"), "F15")
        self.assertEqual(location["page"], 4)
        self.assertEqual(location["highlight_mode"], "sentence")
        self.assertEqual(location["match_status"], "exact")
        self.assertIn("Q4(N=47", location["matched_text"])
        self.assertTrue(location["value_rects"])
        self.assertFalse(location["multi_page"])
        self.assertFalse(location["split_across_cells"])

    def test_f15_support_uses_sentence_and_exact_value(self) -> None:
        location = _finding(_prep("supporting_doc"), "F15")
        self.assertEqual(location["page"], 6)
        self.assertEqual(location["highlight_mode"], "sentence")
        self.assertIn("N", location["matched_text"])
        self.assertIn("44", location["matched_text"])
        self.assertTrue(location["value_rects"])

    def test_f10_url_regression(self) -> None:
        location = _finding(_prep("report_final"), "F10")
        self.assertEqual(location["page"], 5)
        self.assertIn("https://", location["matched_text"])

    def test_f13_section_regression(self) -> None:
        locations = [
            item
            for item in _prep("supporting_doc").get("findings") or []
            if item.get("check") == "F13"
        ]
        self.assertTrue(locations)
        self.assertTrue(any(item.get("page") == 4 for item in locations))
        self.assertTrue(any(item.get("page") == 2 for item in locations))

    def test_a5_stays_in_part_a_never_matches_month_7_12(self) -> None:
        location = _finding(_prep("report_final"), "A5")
        self.assertEqual(location["page"], 1)
        self.assertNotIn("Month 7-12", location["matched_text"])
        self.assertIn("Part A", location["matched_text"])
        self.assertEqual(location["match_status"], "section")

    def test_a5_with_enriched_evidence_highlights_reporting_period_row(self) -> None:
        pdf_path = SAMPLE_RUN / "documents" / "report_final" / "document.pdf"
        with pymupdf.open(str(pdf_path)) as doc:
            pages = [documents._page_lines(p) for p in doc]
            page_sizes = {
                i: (float(p.rect.width), float(p.rect.height))
                for i, p in enumerate(doc, 1)
            }
            sentences = documents._page_sentences(pages)
            rows = documents._page_rows(pages)
            spans = documents._section_spans(pages, page_sizes)
            finding = {
                "check": "A5",
                "severity": "error",
                "expected": "A six-month reporting window",
                "found": "12 month(s)",
                "message": "The report period is not a six-month window.",
            }
            ev = [
                {
                    "file": "report_final",
                    "section": "Part A: Basic Information",
                    "section_key": "part_a",
                    "value": "01/01/2025 to 31/12/2025",
                    "quote": "Reporting Period : 01/01/2025 (Q1 ) to 31/12/2025 (Q4 )",
                }
            ]
            loc = documents._locate_finding(
                pages, sentences, page_sizes, [], finding, ev, doc, rows=rows, spans=spans
            )
        self.assertEqual(loc["page"], 1)
        self.assertEqual(loc["highlight_mode"], "cell")
        self.assertIn("01/01/2025", loc["matched_text"])
        self.assertIn("31/12/2025", loc["matched_text"])
        self.assertGreaterEqual(len(loc["rects"]), 3)
        self.assertGreaterEqual(len(loc["value_rects"]), 2)

    def test_project_b_f8_f9_f12_locations(self) -> None:
        if not SAMPLE_RUN_B.exists():
            self.skipTest("Project B sample run unavailable")
        prep = documents.prepare_document(SAMPLE_RUN_B, "supporting_doc", 1)
        f8 = _finding(prep, "F8")
        f9 = _finding(prep, "F9")
        f12 = _finding(prep, "F12")
        self.assertEqual(f8["page"], 2)
        self.assertIn("Survey by the students for impact assessment", f8["matched_text"])
        self.assertEqual(f9["page"], 2)
        self.assertIn("Survey by the students for impact assessment", f9["matched_text"])
        self.assertEqual(f12["page"], 1)
        self.assertEqual(f12["match_status"], "exact")
        self.assertIn("4-week pet care training", f12["matched_text"])
        self.assertIn("10 programs", f12["matched_text"])


class SyntheticSplitTests(unittest.TestCase):
    def _page(self, lines):
        doc = pymupdf.open()
        page = doc.new_page()
        for text, x, y in lines:
            page.insert_text((x, y), text, fontsize=12)
        return doc, page

    def test_wrapped_lines_form_one_sentence(self) -> None:
        doc, page = self._page(
            [
                ("N", 72, 100),
                ("school", 72, 120),
                ("programme is completed.", 72, 140),
            ]
        )
        with doc:
            page = doc[0]
            page_size = (page.rect.width, page.rect.height)
            lines = documents._page_lines(page)
            sentences = documents._page_sentences([lines])
        self.assertEqual(len(sentences), 1)
        self.assertIn("N school", sentences[0]["text"])
        found = documents._find_sentence(
            sentences,
            {1: page_size},
            "N school",
            "expected",
            85,
        )
        self.assertIsNotNone(found)
        self.assertGreaterEqual(len(found["rects"]), 2)
        self.assertTrue(found["multi_line"])

    def test_line_break_hyphen_is_removed(self) -> None:
        doc, page = self._page(
            [
                ("N-", 72, 100),
                ("school programme", 72, 120),
            ]
        )
        with doc:
            lines = documents._page_lines(page)
            sentences = documents._page_sentences([lines])
        self.assertEqual(len(sentences), 1)
        self.assertIn("N school programme", sentences[0]["text"])

    def test_cross_page_token_fallback(self) -> None:
        doc = pymupdf.open()
        first = doc.new_page()
        first.insert_text((72, 100), "N", fontsize=12)
        second = doc.new_page()
        second.insert_text((72, 100), "school", fontsize=12)
        page1, page2 = doc[0], doc[1]
        pages = [documents._page_lines(page1), documents._page_lines(page2)]
        sizes = {
            1: (page1.rect.width, page1.rect.height),
            2: (page2.rect.width, page2.rect.height),
        }
        found = documents._find_token_across_lines(
            pages, sizes, "N school", "expected", 85
        )
        self.assertIsNotNone(found)
        self.assertTrue(found["multi_page"])

    def test_cross_cell_token_fallback(self) -> None:
        doc = pymupdf.open()
        created = doc.new_page()
        created.insert_text((72, 100), "N", fontsize=12)
        created.insert_text((320, 100), "school", fontsize=12)
        page = doc[0]
        pages = [documents._page_lines(page)]
        sizes = {1: (page.rect.width, page.rect.height)}
        found = documents._find_token_across_lines(
            pages, sizes, "N school", "expected", 85
        )
        self.assertIsNotNone(found)
        self.assertTrue(found["split_across_cells"])

    def test_two_column_wrapped_cell_not_split_by_adjacent_column(self) -> None:
        doc, _ = self._page(
            [
                ("4-week pet care training in basic pet care", 42, 90),
                ("• July - August 2024: A School", 310, 90),
                ("technique, animal body language, pet first aid,", 42, 106),
                ("• July - August 2024: B School", 310, 114),
                ("pet grooming knowledge for 10 programs.", 42, 122),
            ]
        )
        with doc:
            lines = documents._page_lines(doc[0])
            sentences = documents._page_sentences([lines])
        texts = [s["text"] for s in sentences]
        self.assertTrue(
            any("4-week pet care training" in t and "10 programs." in t for t in texts),
            f"Left cell was split across sentences: {texts}",
        )

    def test_horizontal_key_value_row_matches_with_value_rects(self) -> None:
        doc, _ = self._page(
            [
                ("Reporting Period :", 55, 120),
                ("01/01/2025 (Q1)", 186, 120),
                ("to", 310, 120),
                ("31/12/2025 (Q4)", 334, 120),
            ]
        )
        with doc:
            page = doc[0]
            pages = [documents._page_lines(page)]
            sizes = {1: (float(page.rect.width), float(page.rect.height))}
            rows = documents._page_rows(pages)
            finding = {"check": "A5", "expected": "six months", "found": "12 month(s)"}
            ev = [{"file": "report_final", "section": "", "value": "01/01/2025 to 31/12/2025"}]
            loc = documents._locate_finding(
                pages, documents._page_sentences(pages), sizes, [], finding, ev, doc, rows=rows, spans=[]
            )
        self.assertEqual(loc["page"], 1)
        self.assertEqual(loc["highlight_mode"], "cell")
        self.assertEqual(len(loc["rects"]), 4)
        self.assertGreaterEqual(len(loc["value_rects"]), 2)

    def test_unordered_bag_of_words_rejected(self) -> None:
        doc, _ = self._page([("Month 7-12", 275, 456)])
        with doc:
            page = doc[0]
            pages = [documents._page_lines(page)]
            sizes = {1: (float(page.rect.width), float(page.rect.height))}
        self.assertIsNone(documents._find_term(pages, sizes, "12 month", "value"))

    def test_section_scope_prevents_cross_section_bare_value_escape(self) -> None:
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((54, 100), "Part A: Basic Information", fontsize=14)
        page.insert_text((55, 130), "Project: Demo", fontsize=11)
        page.insert_text((54, 240), "Part B: Results", fontsize=14)
        page.insert_text((55, 270), "Attendance rate was 90% overall.", fontsize=11)
        with doc:
            p = doc[0]
            pages = [documents._page_lines(p)]
            sizes = {1: (float(p.rect.width), float(p.rect.height))}
            finding = {"check": "X1", "expected": "90%", "found": "90% mismatch"}
            ev = [{"file": "report_final", "section": "Part A: Basic Information"}]
            loc = documents._locate_finding(
                pages, documents._page_sentences(pages), sizes, [], finding, ev, doc
            )
        self.assertEqual(loc["page"], 1)
        self.assertIn("Part A", loc["matched_text"])
        self.assertEqual(loc["match_status"], "section")

    def test_ellipsis_and_json_quote_sanitization(self) -> None:
        doc, _ = self._page(
            [
                ("Over 90% of youths attended the workshop.", 55, 120),
                ("Survey by the students for impact assessment", 55, 220),
            ]
        )
        with doc:
            p = doc[0]
            pages = [documents._page_lines(p)]
            sizes = {1: (float(p.rect.width), float(p.rect.height))}
            finding_ellipsis = {
                "check": "F8",
                "quote": 'Survey by the students for impact assessment ... metrics: [{"value": "90%"}]',
                "found": "Unlinked survey",
            }
            finding_json = {
                "check": "F9",
                "quote": 'title": "Survey by the students for impact assessment", "report_claim": null',
                "found": "Unlinked survey",
            }
            ev = [{"file": "supporting_doc", "section": "Survey Summary"}]
            loc_e = documents._locate_finding(
                pages, documents._page_sentences(pages), sizes, [], finding_ellipsis, ev, doc
            )
            loc_j = documents._locate_finding(
                pages, documents._page_sentences(pages), sizes, [], finding_json, ev, doc
            )
        self.assertIn("Survey by the students", loc_e["matched_text"])
        self.assertIn("Survey by the students", loc_j["matched_text"])

    def test_compound_section_label_matches_trailing_item(self) -> None:
        doc, _ = self._page(
            [
                ("4-week pet care training in basic pet care", 42, 90),
                ("• July - August 2024: A School", 310, 90),
                ("• September- October 2025: J青年空間", 310, 120),
            ]
        )
        with doc:
            p = doc[0]
            pages = [documents._page_lines(p)]
            sizes = {1: (float(p.rect.width), float(p.rect.height))}
            finding = {
                "check": "F13",
                "expected": "Support record has a name, date, time and location",
                "found": "missing time",
            }
            ev = [
                {
                    "file": "supporting_doc",
                    "section": "4-week pet care training in basic pet care - A School",
                }
            ]
            loc = documents._locate_finding(
                pages, documents._page_sentences(pages), sizes, [], finding, ev, doc
            )
        self.assertEqual(loc["page"], 1)
        self.assertIn("A School", loc["matched_text"])

    def test_cross_page_quote_matches_with_running_footer(self) -> None:
        doc = pymupdf.open()
        p1 = doc.new_page()
        p1.insert_text((55, 100), "III. Accumulative achievement of Key Milestones", fontsize=12)
        p1.insert_text((55, 700), "availability. We are in early discussions with another school partner, A Center and", fontsize=11)
        p1.insert_text((55, 718), "B Council, haven't confirmed the dates yet, but expected to secure the additional", fontsize=11)
        p1.insert_text((295, 790), "2", fontsize=10)
        p1.insert_text((55, 808), "*Please delete as appropriate", fontsize=9)
        p2 = doc.new_page()
        p2.insert_text((55, 80), "8 free SEN youth slots soon. For the paid program, we will enhance outreach", fontsize=11)
        p2.insert_text((55, 98), "through international school networks (including A, B, C, D School).", fontsize=11)
        with doc:
            pages = [documents._page_lines(p) for p in doc]
            sizes = {i + 1: (float(p.rect.width), float(p.rect.height)) for i, p in enumerate(doc)}
            finding = {
                "check": "B7",
                "found": "A Center, B Council",
                "quote": (
                    "We are in early discussions with another school partner, A Center and B Council, "
                    "haven't confirmed the dates yet, but expected to secure the additional "
                    "8 free SEN youth slots soon. For the paid program, we will enhance outreach "
                    "through international school networks (including A, B, C, D School)..."
                ),
            }
            ev = [{"file": "report_final", "section": "Accumulative achievement of Key Milestones"}]
            loc = documents._locate_finding(
                pages, documents._page_sentences(pages), sizes, [], finding, ev, doc
            )
        self.assertEqual(loc["page"], 1)
        self.assertEqual(loc["match_status"], "exact")
        self.assertTrue(loc.get("multi_page"))
        self.assertIn("A Center", loc["matched_text"])
        self.assertGreaterEqual(len(loc["rects"]), 2)

    def test_token_across_lines_prefers_tight_contiguous_span(self) -> None:
        doc, _ = self._page(
            [
                ("Is the project being implemented according to the agreement?", 55, 90),
                ("The overall project progress is on track.", 55, 130),
                ("All of the KPIs were completed.", 55, 150),
            ]
        )
        with doc:
            p = doc[0]
            pages = [documents._page_lines(p)]
            sizes = {1: (float(p.rect.width), float(p.rect.height))}
            loc = documents._find_token_across_lines(
                pages,
                sizes,
                "The overall project progress is on track. All of the KPIs were completed.",
                "quote",
                95,
            )
        self.assertIsNotNone(loc)
        self.assertNotIn("Is the project being implemented", loc["matched_text"])
        self.assertIn("The overall project progress", loc["matched_text"])

    def test_c6_multi_sentence_excludes_part_c_question(self) -> None:
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((54, 70), "Part C: Comment(s) and Follow-up Items(s)", fontsize=13)
        page.insert_text((54, 96), "I.", fontsize=11)
        page.insert_text(
            (92, 96),
            "Is the project being implemented according to the agreement and is the progress",
            fontsize=11,
        )
        page.insert_text((92, 112), "satisfactory?", fontsize=11)
        page.insert_text(
            (98, 146),
            "The overall project progress is on track. All of the KPIs of the first reporting period",
            fontsize=11,
        )
        page.insert_text((98, 162), "were completed.", fontsize=11)
        page.insert_text(
            (98, 194),
            "Based on the above, we are generally satisfied with the project's progress in the",
            fontsize=11,
        )
        page.insert_text(
            (98, 210),
            "first six months of the project period. We recommend the SIEF Secretariat releases",
            fontsize=11,
        )
        page.insert_text((98, 226), "the next installment as scheduled.", fontsize=11)
        with doc:
            pages = [documents._page_lines(doc[0])]
            sizes = {1: (float(doc[0].rect.width), float(doc[0].rect.height))}
            finding = {
                "check": "C6",
                "quote": (
                    "The overall project progress is on track. All of the KPIs of the first reporting period "
                    "were completed. Based on the above, we are generally satisfied with the project's progress in the "
                    "first six months of the project period. We recommend the SIEF Secretariat releases "
                    "the next installment as scheduled."
                ),
            }
            ev = [
                {
                    "file": "report_final",
                    "section": "Part C: Comment(s) and Follow-up Items(s)",
                    "section_key": "part_c",
                }
            ]
            loc = documents._locate_finding(
                pages, documents._page_sentences(pages), sizes, [], finding, ev, doc
            )
        self.assertEqual(loc["page"], 1)
        self.assertEqual(loc["highlight_mode"], "sentence")
        self.assertIn(loc["match_status"], ("exact", "compact"))
        self.assertIn("The overall project progress is on track", loc["matched_text"])
        self.assertNotIn("Is the project being implemented", loc["matched_text"])

    def test_f10_multi_url_cell_highlights_only_broken_url(self) -> None:
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((54, 80), "Website / Social media links", fontsize=12)
        page.insert_text(
            (230, 110),
            "https://www.sie.gov.hk/en/our-work/funded-ventures/",
            fontsize=10,
        )
        page.insert_text((230, 124), "index.html", fontsize=10)
        page.insert_text(
            (230, 140),
            "http://www.sie.gv.hk/n/ou-ork/fundd-ventues/indx.html",
            fontsize=10,
        )
        with doc:
            pages = [documents._page_lines(doc[0])]
            sizes = {1: (float(doc[0].rect.width), float(doc[0].rect.height))}
            finding = {
                "check": "F10",
                "expected": "Link reachable (HTTP 2xx)",
                "found": "Unreachable: http://www.sie.gv.hk/n/ou-ork/fundd-ventues/indx.html",
            }
            ev = [
                {
                    "file": "report_final",
                    "section": "Website / Social media links",
                    "section_key": "links",
                    "value": "http://www.sie.gv.hk/n/ou-ork/fundd-ventues/indx.html",
                    "quote": "http://www.sie.gv.hk/n/ou-ork/fundd-ventues/indx.html",
                }
            ]
            loc = documents._locate_finding(
                pages, documents._page_sentences(pages), sizes, [], finding, ev, doc
            )
        self.assertEqual(loc["page"], 1)
        self.assertIn("sie.gv.hk", loc["matched_text"])
        self.assertNotIn("sie.gov.hk", loc["matched_text"])

    def test_d1_b1_enriched_kpi_row_highlights_k2_q3_q4_not_q1_q2(self) -> None:
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text(
            (54, 90),
            "Accumulative achievement of Key Performance Indicators",
            fontsize=11,
        )
        page.insert_text((54, 114), "Key Performance Indicator", fontsize=10)
        page.insert_text((200, 114), "Month 1-6 (Q1-Q2)", fontsize=10)
        page.insert_text((310, 114), "Month 7-12 (Q3-Q4)", fontsize=10)
        page.insert_text((54, 140), "2 Train SEN Children", fontsize=10)
        page.insert_text((200, 140), "44", fontsize=10)
        page.insert_text((240, 140), "41", fontsize=10)
        page.insert_text((310, 140), "100", fontsize=10)
        page.insert_text((350, 140), "98", fontsize=10)
        with doc:
            pages = [documents._page_lines(doc[0])]
            sizes = {1: (float(doc[0].rect.width), float(doc[0].rect.height))}
            sentences = documents._page_sentences(pages)
            rows = documents._page_rows(pages)
            spans = documents._section_spans(pages, sizes)

            # 1) Bare section fallback must NOT swallow "Month 1-6 (Q1-Q2)".
            bare_loc = documents._locate_finding(
                pages,
                sentences,
                sizes,
                [],
                {"check": "D1", "kpi_id": "K2", "period": "Q3-Q4"},
                [
                    {
                        "file": "report_final",
                        "section": "Accumulative achievement of Key Performance Indicators",
                        "section_key": "kpi",
                    }
                ],
                doc,
                rows=rows,
                spans=spans,
            )
            self.assertEqual(bare_loc["page"], 1)
            self.assertNotIn("Month 1-6", bare_loc["matched_text"])

            # 2) Enriched D1/B1 evidence locks onto KPI 2 row and Q3-Q4 values.
            d1_loc = documents._locate_finding(
                pages,
                sentences,
                sizes,
                [],
                {
                    "check": "D1",
                    "kpi_id": "K2",
                    "period": "Q3-Q4",
                    "expected": "KPI 2 (Train SEN Children) in Q3-Q4 is PARTIALLY_MET (actual 98 < target 100)",
                    "found": "no justification",
                },
                [
                    {
                        "file": "report_final",
                        "section": "Accumulative achievement of Key Performance Indicators",
                        "section_key": "kpi",
                        "quote": "2 Train SEN Children 44 41 100 98",
                        "value": "100 / 98",
                    }
                ],
                doc,
                rows=rows,
                spans=spans,
            )
            self.assertEqual(d1_loc["page"], 1)
            self.assertIn("Train SEN Children", d1_loc["matched_text"])
            self.assertIn("98", d1_loc["matched_text"])
            self.assertNotIn("Month 1-6", d1_loc["matched_text"])
            self.assertGreaterEqual(len(d1_loc["value_rects"]), 2)

    def test_f3_roman_heading_kpi_table_highlights_q5_q6_not_q1_q2(self) -> None:
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((54, 405), "Part B: Project Progress and Achievement", fontsize=12)
        page.insert_text((57, 431), "I.", fontsize=12)
        page.insert_text(
            (93, 431),
            "Accumulative achievement of Key Performance Indicators",
            fontsize=12,
        )
        page.insert_text((290, 457), "Month 1-6", fontsize=12)
        page.insert_text((382, 457), "Month 7-12", fontsize=12)
        page.insert_text((479, 457), "Month 13 - 18", fontsize=12)
        page.insert_text((290, 483), "Target", fontsize=12)
        page.insert_text((336, 483), "Actual", fontsize=12)
        page.insert_text((382, 483), "Target", fontsize=12)
        page.insert_text((430, 483), "Actual", fontsize=12)
        page.insert_text((479, 483), "Target", fontsize=12)
        page.insert_text((528, 483), "Actual", fontsize=12)
        page.insert_text((98, 509), "1", fontsize=12)
        page.insert_text((115, 509), "SEN youths recruited", fontsize=12)
        page.insert_text((290, 509), "40", fontsize=12)
        page.insert_text((336, 509), "40", fontsize=12)
        page.insert_text((382, 509), "80", fontsize=12)
        page.insert_text((430, 509), "82", fontsize=12)
        page.insert_text((479, 509), "120", fontsize=12)
        page.insert_text((528, 509), "100", fontsize=12)
        page.insert_text((98, 535), "2", fontsize=12)
        page.insert_text((115, 535), "Number of programs launched", fontsize=12)
        page.insert_text((290, 535), "3", fontsize=12)
        page.insert_text((336, 535), "3", fontsize=12)
        page.insert_text((382, 535), "6", fontsize=12)
        page.insert_text((430, 535), "9", fontsize=12)
        page.insert_text((479, 535), "9", fontsize=12)
        page.insert_text((528, 535), "10", fontsize=12)
        page.insert_text((57, 630), "II.", fontsize=12)
        page.insert_text(
            (93, 630),
            "Reason(s) for not achieving the KPI(s) and proposed remedial action(s)",
            fontsize=12,
        )
        with doc:
            pages = [documents._page_lines(doc[0])]
            sizes = {1: (float(doc[0].rect.width), float(doc[0].rect.height))}
            sentences = documents._page_sentences(pages)
            rows = documents._page_rows(pages)
            spans = documents._section_spans(pages, sizes)

            # 1) Bare section fallback must highlight only the heading, never Month 1-6.
            bare_loc = documents._locate_finding(
                pages,
                sentences,
                sizes,
                [],
                {"check": "F3", "kpi_id": "K1", "period": "Month 13-18 (Q5-Q6)"},
                [
                    {
                        "file": "report_final",
                        "section": "Accumulative achievement of Key Performance Indicators",
                    }
                ],
                doc,
                rows=rows,
                spans=spans,
            )
            self.assertEqual(bare_loc["page"], 1)
            self.assertIn("Accumulative achievement", bare_loc["matched_text"])
            self.assertNotIn("Month 1-6", bare_loc["matched_text"])
            self.assertNotIn("40", bare_loc["matched_text"])

            # 2) F3 with key-value quote highlights KPI 1 label + Month 13-18 (120, 100).
            f3_loc = documents._locate_finding(
                pages,
                sentences,
                sizes,
                [],
                {
                    "check": "F3",
                    "kpi_id": "K1",
                    "period": "Month 13-18 (Q5-Q6)",
                    "expected": "Target: 120 SEN youths recruited.",
                    "found": "Actual: 100 SEN youths recruited.",
                    "quote": "Target: 120 | Actual: 100",
                },
                [
                    {
                        "file": "report_final",
                        "section": "Accumulative achievement of Key Performance Indicators",
                    }
                ],
                doc,
                rows=rows,
                spans=spans,
            )
            self.assertEqual(f3_loc["page"], 1)
            self.assertEqual(f3_loc["highlight_mode"], "cell")
            self.assertIn("SEN youths recruited", f3_loc["matched_text"])
            self.assertIn("120", f3_loc["matched_text"])
            self.assertIn("100", f3_loc["matched_text"])
            self.assertNotIn("Month 1-6", f3_loc["matched_text"])
            self.assertNotIn("40", f3_loc["matched_text"])
            self.assertEqual(len(f3_loc["value_rects"]), 2)
            for rect in f3_loc["value_rects"]:
                self.assertGreater(rect[0], 0.75)


class CurrentRunRegressionTests(unittest.TestCase):
    def test_project_b_2c5bbad8_f3_highlights_q5_q6_not_q1_q2(self) -> None:
        if not RUN_PROJECT_B_2C5BBAD8.exists():
            self.skipTest("Run 1796376572-9c98cd48 (2c5bbad8) unavailable")
        prep = documents.prepare_document(RUN_PROJECT_B_2C5BBAD8, "report_final", 1)
        f3 = _finding(prep, "F3")
        self.assertEqual(f3["page"], 1)
        self.assertEqual(f3["highlight_mode"], "cell")
        self.assertIn("SEN youths recruited", f3["matched_text"])
        self.assertIn("120", f3["matched_text"])
        self.assertIn("100", f3["matched_text"])
        self.assertNotIn("Month 1-6", f3["matched_text"])
        self.assertNotIn("40", f3["matched_text"])
        self.assertEqual(len(f3["value_rects"]), 2)
        for rect in f3["value_rects"]:
            self.assertGreater(rect[0], 0.75)

        b7 = _finding(prep, "B7")
        self.assertEqual(b7["page"], 1)
        self.assertIn("We are in early discussions", b7["matched_text"])
        self.assertFalse(b7["matched_text"].endswith(" 1"))

        c6 = _finding(prep, "C6")
        self.assertEqual(c6["page"], 13)
        self.assertIn("recruitment of SEN youths", c6["matched_text"])

    def test_project_a_current_run_no_regression(self) -> None:
        if not RUN_PROJECT_A_CURRENT.exists():
            self.skipTest("Run 1796376097-6ca72cff unavailable")
        report_prep = documents.prepare_document(RUN_PROJECT_A_CURRENT, "report_final", 1)
        a5 = _finding(report_prep, "A5")
        self.assertEqual(a5["page"], 1)
        self.assertEqual(a5["highlight_mode"], "cell")
        self.assertIn("01/01/2025", a5["matched_text"])
        self.assertIn("31/12/2025", a5["matched_text"])

        f10 = _finding(report_prep, "F10")
        self.assertEqual(f10["page"], 5)
        self.assertIn("https://", f10["matched_text"])

        f15_r = _finding(report_prep, "F15")
        self.assertEqual(f15_r["page"], 4)
        self.assertIn("Q4(N=47", f15_r["matched_text"])

        support_prep = documents.prepare_document(RUN_PROJECT_A_CURRENT, "supporting_doc", 1)
        f15_s = _finding(support_prep, "F15")
        self.assertEqual(f15_s["page"], 6)
        self.assertIn("44", f15_s["matched_text"])

    def test_multi_evidence_same_role_locates_each_section(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            doc_dir = run_dir / "documents" / "report_final"
            doc_dir.mkdir(parents=True, exist_ok=True)
            pdf_path = doc_dir / "document.pdf"
            doc = pymupdf.open()
            p1 = doc.new_page()
            p1.insert_text((72, 100), "Part B.2 Justification", fontsize=12)
            p1.insert_text((72, 130), "We are in early discussions with another school partner.", fontsize=11)
            p2 = doc.new_page()
            p2.insert_text((72, 100), "Part C Intermediary Comments", fontsize=12)
            p2.insert_text((72, 130), "SII discussed with A Centre and B Council for quotas.", fontsize=11)
            doc.save(str(pdf_path))
            doc.close()

            documents.save_manifest(
                run_dir,
                {
                    "documents": {
                        "report_final": {
                            "role": "report_final",
                            "index": 1,
                            "filename": "report.docx",
                            "original": "documents/report_final/original.docx",
                            "pdf": "documents/report_final/document.pdf",
                            "pages": 2,
                            "status": "ready",
                        }
                    }
                },
            )
            (run_dir / "final.json").write_text(
                json.dumps(
                    {
                        "findings": [
                            {
                                "check": "B7",
                                "severity": "warning",
                                "message": "Generic roles and anonymised labels used.",
                                "evidence": [
                                    {
                                        "file": "report_final",
                                        "section": "Part B.2 Justification",
                                        "quote": "another school partner",
                                    },
                                    {
                                        "file": "report_final",
                                        "section": "Part C Intermediary Comments",
                                        "quote": "A Centre and B Council",
                                    },
                                ],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            prep = documents.prepare_document(run_dir, "report_final", 1)
            b7 = _finding(prep, "B7")
            ev_locs = b7.get("evidence_locations") or []
            self.assertEqual(len(ev_locs), 2)
            self.assertEqual(ev_locs[0]["evidence_index"], 0)
            self.assertEqual(ev_locs[0]["page"], 1)
            self.assertEqual(ev_locs[1]["evidence_index"], 1)
            self.assertEqual(ev_locs[1]["page"], 2)


if __name__ == "__main__":
    unittest.main()
