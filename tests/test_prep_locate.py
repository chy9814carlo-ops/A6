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


def _prep(role: str) -> dict:
    return documents.prepare_document(SAMPLE_RUN, role, 1)


def _finding(prep: dict, check: str) -> dict:
    for item in prep.get("findings") or []:
        if item.get("check") == check:
            return item
    raise AssertionError("finding %s not found" % check)


class SampleRunLocatorTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
