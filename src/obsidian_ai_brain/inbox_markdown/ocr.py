from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from .model import ConversionError


class VisionOCR:
    def __init__(self, app_dir: Path | None, languages: list[str]) -> None:
        self.app_dir = app_dir or Path(__file__).resolve().parent
        self.languages = languages
        custom = self.app_dir / "ocr" / "VisionOCR.swift"
        bundled = Path(__file__).resolve().parent / "ocr_native" / "VisionOCR.swift"
        self.source = custom if custom.exists() else bundled
        self.binary = self._cache_dir() / "vision-ocr"

    @staticmethod
    def _cache_dir() -> Path:
        try:
            completed = subprocess.run(
                ["/usr/bin/getconf", "DARWIN_USER_CACHE_DIR"],
                check=True,
                capture_output=True,
                text=True,
            )
            base = Path(completed.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            base = Path(tempfile.gettempdir())
        return base / "obsidian-ai-brain-ocr"

    def available(self) -> bool:
        return Path("/usr/bin/xcrun").exists() and self.source.exists()

    def _build(self) -> None:
        self.binary.parent.mkdir(parents=True, exist_ok=True)
        if self.binary.exists() and self.binary.stat().st_mtime_ns >= self.source.stat().st_mtime_ns:
            return
        completed = subprocess.run(
            [
                "/usr/bin/xcrun",
                "swiftc",
                str(self.source),
                "-O",
                "-framework",
                "Vision",
                "-o",
                str(self.binary),
            ],
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            raise ConversionError(f"Failed to compile macOS Vision OCR helper: {completed.stderr.strip()}")

    def recognize(self, image_path: Path) -> tuple[str, dict[str, object]]:
        if not self.available():
            raise ConversionError("macOS Vision OCR is unavailable on this platform.")
        self._build()
        completed = subprocess.run(
            [str(self.binary), str(image_path), ",".join(self.languages)],
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            raise ConversionError(f"Vision OCR failed: {completed.stderr.strip()}")
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise ConversionError("Vision OCR returned invalid JSON.") from exc
        lines = [item["text"].strip() for item in payload.get("observations", []) if item.get("text", "").strip()]
        conf = [float(item.get("confidence", 0)) for item in payload.get("observations", [])]
        metadata = {
            "ocr_engine": "macOS Vision",
            "ocr_languages": payload.get("languages", self.languages),
            "ocr_average_confidence": round(sum(conf) / len(conf), 4) if conf else None,
        }
        return "\n\n".join(lines).strip(), metadata
