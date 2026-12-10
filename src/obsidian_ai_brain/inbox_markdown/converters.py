from __future__ import annotations

import html
import hashlib
import posixpath
import re
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree as ET

from .model import ConversionContext, ConversionError, ConversionResult
from .ocr import VisionOCR
from .utils import (
    clean_markdown,
    column_name,
    decode_text,
    markdown_table,
    nonempty_strings,
    relative_markdown_link,
    safe_asset_name,
)


Converter = Callable[[ConversionContext], ConversionResult]


def _save_asset(ctx: ConversionContext, name: str, data: bytes, fallback: str) -> tuple[Path, str]:
    ctx.assets_dir.mkdir(parents=True, exist_ok=True)
    path = ctx.assets_dir / safe_asset_name(name, fallback)
    if path.exists() and path.read_bytes() != data:
        digest = hashlib.sha256(data).hexdigest()[:12]
        path = path.with_name(f"{path.stem}-{digest}{path.suffix}")
    if not path.exists():
        path.write_bytes(data)
    return path, relative_markdown_link(ctx.output, path)


def convert_text(ctx: ConversionContext) -> ConversionResult:
    text, encoding, warnings = decode_text(ctx.source.read_bytes())
    return ConversionResult(clean_markdown(text), "plain-text", warnings, {"source_encoding": encoding})


def convert_markdown(ctx: ConversionContext) -> ConversionResult:
    text, encoding, warnings = decode_text(ctx.source.read_bytes())
    return ConversionResult(text, "markdown-pass-through", warnings, {"source_encoding": encoding, "preserved_verbatim": True})


def _html_to_markdown(raw_html: str) -> tuple[str, str | None, list[str]]:
    from bs4 import BeautifulSoup
    from markdownify import markdownify

    soup = BeautifulSoup(raw_html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else None
    for element in soup(["script", "style", "noscript", "template"]):
        element.decompose()
    converted = markdownify(str(soup.body or soup), heading_style="ATX", bullets="-")
    warnings: list[str] = []
    if soup.select_one("math, m\\:math"):
        warnings.append("检测到网页公式；已保留可见文本，但公式语义可能有损失。")
    return clean_markdown(converted), title, warnings


def convert_html(ctx: ConversionContext) -> ConversionResult:
    raw, encoding, warnings = decode_text(ctx.source.read_bytes())
    body, title, html_warnings = _html_to_markdown(raw)
    warnings.extend(html_warnings)
    return ConversionResult(body, "beautifulsoup+markdownify", warnings, {"source_encoding": encoding, "document_title": title})


def _render_runs(paragraph: Any) -> str:
    pieces: list[str] = []
    inner_content = paragraph.iter_inner_content() if hasattr(paragraph, "iter_inner_content") else paragraph.runs
    for item in inner_content:
        if hasattr(item, "url"):
            label = item.text.strip()
            url = item.url
            if label and url:
                pieces.append(f"[{label}]({url})")
            elif label:
                pieces.append(label)
            continue
        run = item
        text = run.text
        if not text:
            continue
        if run.bold and run.italic:
            text = f"***{text}***"
        elif run.bold:
            text = f"**{text}**"
        elif run.italic:
            text = f"*{text}*"
        if run.font.strike:
            text = f"~~{text}~~"
        pieces.append(text)
    rendered = "".join(pieces).strip()
    return rendered or paragraph.text.strip()


def _docx_table(table: Any) -> str:
    rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
    if not rows:
        return ""
    return markdown_table(rows[1:], rows[0])


def convert_docx(ctx: ConversionContext) -> ConversionResult:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = Document(ctx.source)
    chunks: list[str] = []
    warnings: list[str] = []
    equation_count = 0
    for block in document.iter_inner_content():
        if isinstance(block, Paragraph):
            text = _render_runs(block)
            xml = block._p.xml
            if "<m:oMath" in xml:
                equation_count += 1
                math_text = "".join(block._p.itertext()).strip()
                text = text or math_text or "[公式未能可靠转写]"
            if not text:
                continue
            style = (block.style.name or "") if block.style else ""
            heading = re.match(r"Heading\s+(\d+)", style, flags=re.I)
            if heading:
                level = min(int(heading.group(1)), 6)
                chunks.append(f"{'#' * level} {text}")
            elif "List Bullet" in style:
                chunks.append(f"- {text}")
            elif "List Number" in style:
                chunks.append(f"1. {text}")
            else:
                chunks.append(text)
        elif isinstance(block, Table):
            rendered = _docx_table(block)
            if rendered:
                chunks.append(rendered)

    asset_links: list[str] = []
    with zipfile.ZipFile(ctx.source) as archive:
        for index, member in enumerate(sorted(name for name in archive.namelist() if name.startswith("word/media/")), 1):
            asset, link = _save_asset(ctx, PurePosixPath(member).name, archive.read(member), f"image-{index}.bin")
            asset_links.append(f"![{asset.name}]({link})")
        if "word/footnotes.xml" in archive.namelist():
            root = ET.fromstring(archive.read("word/footnotes.xml"))
            notes = []
            for footnote in root:
                note_text = "".join(footnote.itertext()).strip()
                if note_text:
                    notes.append(note_text)
            if notes:
                chunks.append("## 脚注\n\n" + "\n".join(f"{index}. {note}" for index, note in enumerate(notes, 1)))

    if asset_links:
        chunks.append("## 文档内嵌图片\n\n" + "\n\n".join(asset_links))
        warnings.append("内嵌图片已提取到附件目录，但无法完全还原其在 Word 版面中的精确位置。")
    if equation_count:
        warnings.append(f"检测到 {equation_count} 处 Word 公式；仅保留可提取文本，未转换为 LaTeX。")
    properties = document.core_properties
    metadata = {
        "document_title": properties.title or None,
        "document_author": properties.author or None,
        "embedded_images": len(asset_links),
        "equations_detected": equation_count,
    }
    return ConversionResult(clean_markdown("\n\n".join(chunks)), "python-docx", warnings, metadata)


def _pptx_table(shape: Any) -> str:
    rows = [[cell.text.strip() for cell in row.cells] for row in shape.table.rows]
    return markdown_table(rows[1:], rows[0]) if rows else ""


def convert_pptx(ctx: ConversionContext) -> ConversionResult:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    deck = Presentation(ctx.source)
    chunks: list[str] = []
    warnings: list[str] = []
    image_count = 0
    chart_count = 0
    for slide_number, slide in enumerate(deck.slides, 1):
        title = slide.shapes.title.text.strip() if slide.shapes.title and slide.shapes.title.has_text_frame else ""
        heading = f"## 幻灯片 {slide_number}" + (f" — {title}" if title else "")
        slide_chunks = [f"<!-- slide: {slide_number} -->", heading]
        shapes = sorted(slide.shapes, key=lambda item: (getattr(item, "top", 0), getattr(item, "left", 0)))
        for shape in shapes:
            if shape == slide.shapes.title:
                continue
            if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                image_count += 1
                extension = getattr(shape.image, "ext", "bin")
                asset, link = _save_asset(
                    ctx,
                    f"slide-{slide_number}-image-{image_count}.{extension}",
                    shape.image.blob,
                    f"slide-{slide_number}-image-{image_count}.bin",
                )
                slide_chunks.append(f"![{asset.name}]({link})")
            elif getattr(shape, "has_table", False):
                table = _pptx_table(shape)
                if table:
                    slide_chunks.append(table)
            elif getattr(shape, "has_chart", False):
                chart_count += 1
                slide_chunks.append("[图表：请回到原幻灯片核对图形与数据关系]")
            elif getattr(shape, "has_text_frame", False):
                lines: list[str] = []
                for paragraph in shape.text_frame.paragraphs:
                    text = paragraph.text.strip()
                    if not text:
                        continue
                    prefix = "  " * paragraph.level + "- " if paragraph.level or len(shape.text_frame.paragraphs) > 1 else ""
                    lines.append(prefix + text)
                if lines:
                    slide_chunks.append("\n".join(lines))
        try:
            notes = slide.notes_slide.notes_text_frame.text.strip()
        except (AttributeError, ValueError):
            notes = ""
        if notes:
            slide_chunks.append("### 演讲者备注\n\n" + notes)
        chunks.append("\n\n".join(slide_chunks))
    if image_count:
        warnings.append("已提取幻灯片图片；复杂叠放、裁剪、动画和精确坐标不会在 Markdown 中还原。")
    if chart_count:
        warnings.append(f"检测到 {chart_count} 个图表；MVP 保留占位提示，不重建图表视觉。")
    return ConversionResult(
        clean_markdown("\n\n".join(chunks)),
        "python-pptx",
        warnings,
        {"slides": len(deck.slides), "embedded_images": image_count, "charts_detected": chart_count},
    )


def _cell_value(cell: Any) -> object:
    value = cell.value
    if value is None:
        return ""
    hyperlink = getattr(cell, "hyperlink", None)
    if hyperlink and hyperlink.target:
        label = str(value) if str(value).strip() else hyperlink.target
        return f"[{label}]({hyperlink.target})"
    return value


def _trim_sheet_rows(sheet: Any, limit: int) -> tuple[list[list[object]], bool]:
    rows: list[list[object]] = []
    truncated = False
    cells_seen = 0
    for raw_row in sheet.iter_rows():
        row = [_cell_value(cell) for cell in raw_row]
        while row and row[-1] in (None, ""):
            row.pop()
        if row:
            cells_seen += len(row)
            if cells_seen > limit:
                truncated = True
                break
            rows.append(row)
    return rows, truncated


def _infer_headers(rows: list[list[object]]) -> tuple[list[object], list[list[object]], bool]:
    width = max((len(row) for row in rows), default=0)
    if not rows or width == 0:
        return [], [], False
    first = rows[0] + [""] * (width - len(rows[0]))
    values = nonempty_strings(first)
    string_ratio = sum(isinstance(value, str) and bool(value.strip()) for value in first) / width
    unique = len(values) == len(set(values))
    if values and string_ratio >= 0.6 and unique:
        return first, rows[1:], True
    return [f"列 {column_name(index)}" for index in range(1, width + 1)], rows, False


def convert_xlsx(ctx: ConversionContext) -> ConversionResult:
    from openpyxl import load_workbook

    workbook = load_workbook(ctx.source, data_only=False, read_only=False)
    chunks: list[str] = []
    warnings: list[str] = []
    inferred: list[str] = []
    truncated_sheets: list[str] = []
    formula_count = 0
    for sheet in workbook.worksheets:
        rows, truncated = _trim_sheet_rows(sheet, 20_000)
        chunks.append(f"## 工作表：{sheet.title}")
        if not rows:
            chunks.append("_空工作表_\n")
            continue
        headers, body, used_first_row = _infer_headers(rows)
        if used_first_row:
            inferred.append(sheet.title)
        chunks.append(markdown_table(body, headers))
        formula_count += sum(1 for row in rows for value in row if isinstance(value, str) and value.startswith("="))
        if sheet.sheet_state != "visible":
            chunks.append(f"\n> [!note] 原工作表状态：{sheet.sheet_state}")
        if truncated:
            truncated_sheets.append(sheet.title)
            chunks.append("\n> [!warning] 本工作表超过 20,000 个非空单元格，MVP 已停止继续展开。")
    if formula_count:
        warnings.append(f"保留了 {formula_count} 个公式表达式，但未重新计算公式结果。")
    if inferred:
        warnings.append("以下工作表将首个非空行推断为表头：" + "、".join(inferred) + "。")
    if truncated_sheets:
        warnings.append("以下大工作表已截断：" + "、".join(truncated_sheets) + "。")
    chart_count = sum(len(getattr(sheet, "_charts", [])) for sheet in workbook.worksheets)
    image_count = sum(len(getattr(sheet, "_images", [])) for sheet in workbook.worksheets)
    if chart_count:
        warnings.append(f"检测到 {chart_count} 个工作簿图表；Markdown 输出不重建图表视觉。")
    if image_count:
        warnings.append(f"检测到 {image_count} 张工作表图片；MVP 未提取其定位关系。")
    return ConversionResult(
        clean_markdown("\n\n".join(chunks)),
        "openpyxl",
        warnings,
        {
            "worksheets": workbook.sheetnames,
            "formula_count": formula_count,
            "charts_detected": chart_count,
            "images_detected": image_count,
            "truncated_sheets": truncated_sheets,
        },
    )


def _epub_rootfile(archive: zipfile.ZipFile) -> str:
    try:
        root = ET.fromstring(archive.read("META-INF/container.xml"))
    except (KeyError, ET.ParseError) as exc:
        raise ConversionError("EPUB 缺少有效的 META-INF/container.xml。") from exc
    for element in root.iter():
        if element.tag.endswith("rootfile") and element.attrib.get("full-path"):
            return element.attrib["full-path"]
    raise ConversionError("EPUB 未声明内容清单。")


def _normalize_zip_path(base: str, href: str) -> str:
    href_path = unquote(urlparse(href).path)
    return posixpath.normpath(posixpath.join(posixpath.dirname(base), href_path))


def convert_epub(ctx: ConversionContext) -> ConversionResult:
    from bs4 import BeautifulSoup
    from markdownify import markdownify

    chunks: list[str] = []
    warnings: list[str] = []
    image_count = 0
    with zipfile.ZipFile(ctx.source) as archive:
        opf_path = _epub_rootfile(archive)
        try:
            opf = ET.fromstring(archive.read(opf_path))
        except (KeyError, ET.ParseError) as exc:
            raise ConversionError("EPUB 内容清单无法读取。") from exc
        manifest: dict[str, str] = {}
        spine: list[str] = []
        title: str | None = None
        for element in opf.iter():
            local = element.tag.rsplit("}", 1)[-1]
            if local == "item" and element.attrib.get("id") and element.attrib.get("href"):
                manifest[element.attrib["id"]] = element.attrib["href"]
            elif local == "itemref" and element.attrib.get("idref"):
                spine.append(element.attrib["idref"])
            elif local == "title" and element.text and not title:
                title = element.text.strip()
        for chapter_number, item_id in enumerate(spine, 1):
            href = manifest.get(item_id)
            if not href:
                continue
            member = _normalize_zip_path(opf_path, href)
            try:
                raw = archive.read(member)
            except KeyError:
                warnings.append(f"EPUB 章节缺失：{member}")
                continue
            text, _, decode_warnings = decode_text(raw)
            warnings.extend(decode_warnings)
            soup = BeautifulSoup(text, "html.parser")
            for element in soup(["script", "style", "noscript", "template"]):
                element.decompose()
            for img in soup.find_all("img"):
                source = img.get("src")
                if not source:
                    continue
                image_member = _normalize_zip_path(member, source)
                try:
                    image_data = archive.read(image_member)
                except KeyError:
                    continue
                image_count += 1
                asset, link = _save_asset(ctx, PurePosixPath(image_member).name, image_data, f"epub-image-{image_count}.bin")
                img["src"] = link
                img["alt"] = img.get("alt") or asset.stem
            converted = markdownify(str(soup.body or soup), heading_style="ATX", bullets="-")
            chunks.append(f"<!-- epub-item: {html.escape(member)} -->\n\n{clean_markdown(converted)}")
    if not chunks:
        raise ConversionError("EPUB 没有可按阅读顺序提取的正文。")
    if image_count:
        warnings.append("EPUB 图片已提取；原书字体、分页和复杂排版不会在 Markdown 中还原。")
    return ConversionResult(
        clean_markdown("\n\n".join(chunks)),
        "epub-zip+markdownify",
        warnings,
        {"document_title": title, "spine_items": len(chunks), "embedded_images": image_count},
    )


def _page_ocr(ctx: ConversionContext, page: Any, page_number: int) -> tuple[str, dict[str, object]]:
    ocr = VisionOCR(ctx.app_dir, ctx.ocr_languages)
    with tempfile.TemporaryDirectory(prefix="ump-pdf-") as temp_dir:
        image_path = Path(temp_dir) / f"page-{page_number}.png"
        rendered = page.to_image(resolution=ctx.pdf_ocr_dpi)
        rendered.original.save(image_path, format="PNG")
        return ocr.recognize(image_path)


def convert_pdf(ctx: ConversionContext) -> ConversionResult:
    import pdfplumber

    chunks: list[str] = []
    warnings: list[str] = []
    ocr_pages: list[int] = []
    sparse_pages: list[int] = []
    table_count = 0
    metadata: dict[str, object] = {}
    try:
        pdf = pdfplumber.open(ctx.source)
    except Exception as exc:
        raise ConversionError(f"PDF 无法打开，可能已加密或损坏：{exc}") from exc
    with pdf:
        metadata["pages"] = len(pdf.pages)
        metadata["pdf_metadata"] = {str(key): str(value) for key, value in (pdf.metadata or {}).items() if value not in (None, "")}
        for page_number, page in enumerate(pdf.pages, 1):
            text = (page.extract_text(x_tolerance=2, y_tolerance=3) or "").strip()
            visible_count = len(re.sub(r"\s+", "", text))
            page_metadata: dict[str, object] = {}
            if visible_count < 40:
                sparse_pages.append(page_number)
                if ctx.ocr_enabled:
                    try:
                        ocr_text, page_metadata = _page_ocr(ctx, page, page_number)
                    except Exception as exc:
                        warnings.append(f"第 {page_number} 页 OCR 失败：{exc}")
                    else:
                        if len(ocr_text) > visible_count:
                            text = ocr_text
                            ocr_pages.append(page_number)
            chunks.append(f"<!-- page: {page_number} -->\n\n## 第 {page_number} 页")
            chunks.append(text or "_[本页未提取到可读文字]_" )
            try:
                tables = page.extract_tables() or []
            except Exception as exc:
                warnings.append(f"第 {page_number} 页表格识别失败：{exc}")
                tables = []
            rendered_tables: list[str] = []
            for table in tables:
                normalized = [[cell or "" for cell in row] for row in table if row]
                if not normalized:
                    continue
                table_count += 1
                rendered_tables.append(f"### 第 {page_number} 页表格 {len(rendered_tables) + 1}\n\n" + markdown_table(normalized[1:], normalized[0]))
            if rendered_tables:
                chunks.append("\n\n".join(rendered_tables))
            if page_metadata:
                chunks.append(
                    "<!-- ocr: "
                    + ", ".join(f"{key}={value}" for key, value in page_metadata.items() if value is not None)
                    + " -->"
                )
    if sparse_pages and not ctx.ocr_enabled:
        warnings.append("检测到疑似扫描或少文字页面，但 OCR 已关闭：" + "、".join(map(str, sparse_pages)) + "。")
    if ocr_pages:
        warnings.append("以下页面使用 macOS Vision OCR：" + "、".join(map(str, ocr_pages)) + "；请抽查专有名词、公式与表格。")
    if table_count:
        warnings.append("PDF 表格另行附在对应页文字之后，可能与正文出现重复。复杂跨页/合并单元格需回原 PDF 核对。")
    warnings.append("PDF 的多栏阅读顺序、脚注、公式与精确版面无法保证无损；页码标记可用于回溯原文。")
    metadata.update({"ocr_pages": ocr_pages, "sparse_pages": sparse_pages, "tables_detected": table_count})
    return ConversionResult(clean_markdown("\n\n".join(chunks)), "pdfplumber+Vision OCR", warnings, metadata)


def convert_image(ctx: ConversionContext) -> ConversionResult:
    link = ctx.source_link
    chunks = [f"# {ctx.source.stem}", f"![[{link}]]", "## OCR 文字"]
    warnings: list[str] = []
    metadata: dict[str, object] = {}
    if not ctx.ocr_enabled:
        chunks.append("_[OCR 已关闭]_" )
        warnings.append("图片未执行 OCR。")
    else:
        ocr = VisionOCR(ctx.app_dir, ctx.ocr_languages)
        try:
            text, metadata = ocr.recognize(ctx.source)
        except Exception as exc:
            chunks.append("_[OCR 失败，请查看原图]_" )
            warnings.append(str(exc))
        else:
            chunks.append(text or "_[未识别到文字]_" )
            warnings.append("图片 OCR 可能误识别手写体、低分辨率文字、专有名词与复杂表格。")
    return ConversionResult(clean_markdown("\n\n".join(chunks)), "macOS Vision OCR", warnings, metadata)


CONVERTERS: dict[str, Converter] = {
    "text": convert_text,
    "markdown": convert_markdown,
    "html": convert_html,
    "docx": convert_docx,
    "pptx": convert_pptx,
    "xlsx": convert_xlsx,
    "epub": convert_epub,
    "pdf": convert_pdf,
    "image": convert_image,
}


def convert(kind: str, ctx: ConversionContext) -> ConversionResult:
    converter = CONVERTERS.get(kind)
    if converter is None:
        raise ConversionError(f"暂不支持格式：{kind}")
    return converter(ctx)
