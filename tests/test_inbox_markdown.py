"""Integration tests for inbox_markdown Pipeline and macOS Vision OCR."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

from docx import Document
from openpyxl import Workbook
from PIL import Image, ImageDraw, ImageFont
from pptx import Presentation

from obsidian_ai_brain.inbox_markdown.ocr import VisionOCR
from obsidian_ai_brain.inbox_markdown.pipeline import Pipeline


def create_image(path: Path, text: str = "HELLO OCR 123") -> None:
    image = Image.new("RGB", (1200, 300), "white")
    draw = ImageDraw.Draw(image)
    font = None
    for candidate in (
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ):
        try:
            font = ImageFont.truetype(candidate, 84)
            break
        except OSError:
            continue
    draw.text((60, 90), text, fill="black", font=font)
    image.save(path)


def create_epub(path: Path) -> None:
    container = """<?xml version="1.0"?>
<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""
    opf = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Sample Ebook</dc:title></metadata>
  <manifest><item id="ch1" href="chapter.xhtml" media-type="application/xhtml+xml"/></manifest>
  <spine><itemref idref="ch1"/></spine>
</package>"""
    chapter = "<html><body><h1>Chapter 1</h1><p>Book body text.</p></body></html>"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", opf)
        archive.writestr("OEBPS/chapter.xhtml", chapter)


class InboxPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="ump-test-")
        self.root = Path(self.temp.name)
        self.inbox = self.root / "Raw sources" / "Inbox"
        self.inbox.mkdir(parents=True)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def create_fixtures(self) -> None:
        (self.inbox / "note.txt").write_text("Title\n\nPlain text body.\n", encoding="utf-8")
        (self.inbox / "existing.md").write_text("---\ntags: [test]\n---\n# Existing Note\n", encoding="utf-8")
        (self.inbox / "page.html").write_text(
            "<html><head><title>Web Page</title></head><body><h1>Heading</h1>"
            "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table></body></html>",
            encoding="utf-8",
        )

        document = Document()
        document.add_heading("Word Heading", level=1)
        document.add_paragraph("Word paragraph text")
        table = document.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "Col1"
        table.cell(0, 1).text = "Col2"
        table.cell(1, 0).text = "Alpha"
        table.cell(1, 1).text = "Beta"
        document.save(self.inbox / "sample.docx")

        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = "Slide Title"
        slide.placeholders[1].text = "Bullet 1\nBullet 2"
        deck.save(self.inbox / "sample.pptx")

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Metrics"
        sheet.append(["Name", "Value", "Formula"])
        sheet.append(["A", 2, "=B2*2"])
        workbook.save(self.inbox / "sample.xlsx")

        create_epub(self.inbox / "book.epub")
        create_image(self.inbox / "scan.png")
        Image.open(self.inbox / "scan.png").save(self.inbox / "scan.pdf", "PDF", resolution=150)

    def test_all_formats_and_idempotency(self) -> None:
        self.create_fixtures()
        pipeline = Pipeline(self.root)
        first = pipeline.run(ocr_enabled=False)
        self.assertEqual(first.converted, 9, first.failures)
        self.assertEqual(first.failed, 0, first.failures)
        second = pipeline.run(ocr_enabled=False)
        self.assertEqual(second.skipped, 9)

        output = self.root / "Raw sources" / "Markdown"
        self.assertIn("<!-- page: 1 -->", (output / "scan.pdf.md").read_text(encoding="utf-8"))
        self.assertIn("Slide Title", (output / "sample.pptx.md").read_text(encoding="utf-8"))
        self.assertIn("Metrics", (output / "sample.xlsx.md").read_text(encoding="utf-8"))
        markdown = (output / "existing.md.md").read_text(encoding="utf-8")
        self.assertTrue(markdown.startswith("---\ntags: [test]\nump_type:"), markdown[:100])
        self.assertIn("# Existing Note", markdown)

    def test_changed_source_never_overwrites_previous_output(self) -> None:
        source = self.inbox / "note.txt"
        source.write_text("Version 1", encoding="utf-8")
        pipeline = Pipeline(self.root)
        first = pipeline.run(ocr_enabled=False)
        first_output = self.root / first.outputs[0]
        first_content = first_output.read_text(encoding="utf-8")
        source.write_text("Version 2", encoding="utf-8")
        second = pipeline.run(ocr_enabled=False)
        second_output = self.root / second.outputs[0]
        self.assertNotEqual(first_output, second_output)
        self.assertEqual(first_output.read_text(encoding="utf-8"), first_content)
        self.assertIn("Version 2", second_output.read_text(encoding="utf-8"))

    def test_vision_ocr_and_scanned_pdf(self) -> None:
        if sys.platform != "darwin":
            return
        image = self.inbox / "ocr.png"
        create_image(image)
        text, metadata = VisionOCR(None, ["en-US"]).recognize(image)
        self.assertIn("HELLO", text.upper())
        self.assertEqual(metadata["ocr_engine"], "macOS Vision")

        page_img = self.inbox / "page.png"
        create_image(page_img, "SCANNED PDF 456")
        Image.open(page_img).save(self.inbox / "scanned.pdf", "PDF", resolution=150)
        page_img.unlink()
        pipeline = Pipeline(self.root)
        report = pipeline.run(ocr_enabled=True)
        self.assertEqual(report.failed, 0, report.failures)
        scanned_out = [p for p in report.outputs if "scanned.pdf" in p][0]
        output = (self.root / scanned_out).read_text(encoding="utf-8")
        self.assertIn("<!-- page: 1 -->", output)
        self.assertIn("SCANNED", output.upper())
        self.assertIn("conversion_ocr_pages", output)


if __name__ == "__main__":
    unittest.main()
