from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class ConversionContext:
    root: Path
    app_dir: Path
    source: Path
    output: Path
    source_sha256: str
    source_link: str
    assets_dir: Path
    ocr_enabled: bool
    ocr_languages: list[str]
    pdf_ocr_dpi: int


@dataclass(slots=True)
class ConversionResult:
    body: str
    converter: str
    warnings: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


class ConversionError(RuntimeError):
    """A source could not be converted without risking misleading output."""
