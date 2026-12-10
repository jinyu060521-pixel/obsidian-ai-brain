from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Iterable, Sequence


SUPPORTED_EXTENSIONS = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".pptx": "pptx",
    ".xlsx": "xlsx",
    ".html": "html",
    ".htm": "html",
    ".epub": "epub",
    ".txt": "text",
    ".text": "text",
    ".md": "markdown",
    ".markdown": "markdown",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".gif": "image",
    ".webp": "image",
    ".tif": "image",
    ".tiff": "image",
    ".bmp": "image",
    ".heic": "image",
    ".heif": "image",
}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def detect_kind(path: Path) -> str | None:
    kind = SUPPORTED_EXTENSIONS.get(path.suffix.lower())
    if kind:
        return kind
    try:
        header = path.read_bytes()[:16]
    except OSError:
        return None
    if header.startswith(b"%PDF-"):
        return "pdf"
    if header.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF8", b"BM")):
        return "image"
    return None


def media_type(path: Path, kind: str) -> str:
    guessed = mimetypes.guess_type(path.name)[0]
    return guessed or {
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "epub": "application/epub+zip",
        "markdown": "text/markdown",
    }.get(kind, "application/octet-stream")


def decode_text(data: bytes) -> tuple[str, str, list[str]]:
    for encoding in ("utf-8-sig", "utf-16", "gb18030", "big5"):
        try:
            text = data.decode(encoding)
            warnings: list[str] = []
            if encoding != "utf-8-sig":
                warnings.append(f"文本使用 {encoding} 解码；请抽查特殊字符。")
            return text, encoding, warnings
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("latin-1"), "latin-1", ["无法可靠识别编码，已用 latin-1 保底解码。"]


def yaml_scalar(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def render_frontmatter(fields: dict[str, object]) -> str:
    lines = ["---"]
    for key, value in fields.items():
        if isinstance(value, list):
            if value:
                lines.append(f"{key}:")
                lines.extend(f"  - {yaml_scalar(item)}" for item in value)
            else:
                lines.append(f"{key}: []")
        else:
            lines.append(f"{key}: {yaml_scalar(value)}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def add_metadata_to_markdown(original: str, fields: dict[str, object]) -> str:
    """Preserve existing Markdown frontmatter and inject namespaced pipeline fields."""
    pipeline_fields = {f"ump_{key}": value for key, value in fields.items()}
    lines = original.splitlines()
    if lines and lines[0].strip() == "---":
        for index in range(1, min(len(lines), 500)):
            if lines[index].strip() == "---":
                injected = [f"{key}: {yaml_scalar(value)}" for key, value in pipeline_fields.items()]
                return "\n".join(lines[:index] + injected + lines[index:]) + ("\n" if original.endswith("\n") else "")
    return render_frontmatter(pipeline_fields) + "\n" + original


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def escape_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        text = value.isoformat()
    else:
        text = str(value)
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r\n", "<br>").replace("\n", "<br>")


def markdown_table(rows: Sequence[Sequence[object]], headers: Sequence[object] | None = None) -> str:
    if not rows and not headers:
        return ""
    width = max([len(headers or [])] + [len(row) for row in rows])
    if width == 0:
        return ""
    head = list(headers or [f"列 {index + 1}" for index in range(width)])
    head += [""] * (width - len(head))
    body = [list(row) + [""] * (width - len(row)) for row in rows]
    rendered = ["| " + " | ".join(escape_cell(cell) for cell in head) + " |"]
    rendered.append("| " + " | ".join("---" for _ in range(width)) + " |")
    rendered.extend("| " + " | ".join(escape_cell(cell) for cell in row) + " |" for row in body)
    return "\n".join(rendered)


def clean_markdown(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip() + "\n"


def unique_output_path(preferred: Path, source_hash: str) -> Path:
    if not preferred.exists():
        return preferred
    candidate = preferred.with_name(f"{preferred.stem}.{source_hash[:12]}{preferred.suffix}")
    counter = 2
    while candidate.exists():
        candidate = preferred.with_name(f"{preferred.stem}.{source_hash[:12]}.v{counter}{preferred.suffix}")
        counter += 1
    return candidate


def relative_markdown_link(from_file: Path, to_file: Path) -> str:
    return Path(os.path.relpath(to_file, start=from_file.parent)).as_posix()


def safe_asset_name(name: str, fallback: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+", "-", Path(name).name).strip("-.")
    return cleaned or fallback


def is_probably_heading(text: str) -> bool:
    stripped = text.strip()
    return 0 < len(stripped) <= 100 and not stripped.endswith(("。", ".", "；", ";"))


def column_name(index: int) -> str:
    result = ""
    n = index
    while n:
        n, remainder = divmod(n - 1, 26)
        result = chr(65 + remainder) + result
    return result


def nonempty_strings(values: Iterable[object]) -> list[str]:
    return [str(value).strip() for value in values if value is not None and str(value).strip()]
