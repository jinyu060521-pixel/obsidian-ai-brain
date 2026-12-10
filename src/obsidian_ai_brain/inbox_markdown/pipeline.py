from __future__ import annotations

import json
import traceback
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from . import __version__
from .converters import convert
from .model import ConversionContext
from .utils import (
    add_metadata_to_markdown,
    atomic_write_text,
    detect_kind,
    media_type,
    render_frontmatter,
    sha256_file,
    unique_output_path,
)


SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(slots=True)
class RunReport:
    converted: int = 0
    skipped: int = 0
    failed: int = 0
    unsupported: int = 0
    outputs: list[str] | None = None
    failures: list[dict[str, str]] | None = None

    def __post_init__(self) -> None:
        self.outputs = self.outputs or []
        self.failures = self.failures or []


class Pipeline:
    def __init__(self, root: Path, app_dir: Path | None = None) -> None:
        self.root = root.resolve()
        default_app = self.root / ".universal-markdown"
        package_dir = Path(__file__).resolve().parent
        self.app_dir = (app_dir or (default_app if (default_app / "config.json").exists() else package_dir)).resolve()
        self.config = self._load_config()
        self.inbox = (self.root / self.config["inbox"]).resolve()
        self.output_dir = (self.root / self.config["output"]).resolve()
        self.processing_dir = (self.root / self.config["processing"]).resolve()
        self.state_path = self.processing_dir / "state.json"
        self.jobs_dir = self.processing_dir / "jobs"
        self.state = self._load_state()

    def _load_config(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "inbox": "Raw sources/Inbox",
            "output": "Raw sources/Markdown",
            "processing": ".universal-markdown/processing",
            "ocr_enabled": True,
            "ocr_languages": ["zh-Hans", "en-US"],
            "pdf_ocr_dpi": 180,
            "ignore_names": [".DS_Store"],
        }
        path = self.app_dir / "config.json"
        if path.exists():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            defaults.update(loaded)
        return defaults

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"version": 1, "files": {}}
        try:
            loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"version": 1, "files": {}}
        loaded.setdefault("version", 1)
        loaded.setdefault("files", {})
        return loaded

    def _save_state(self) -> None:
        payload = json.dumps(self.state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        atomic_write_text(self.state_path, payload)

    def _source_key(self, source: Path) -> str:
        return source.relative_to(self.inbox).as_posix()

    def _preferred_output(self, source: Path) -> Path:
        relative = source.relative_to(self.inbox)
        return self.output_dir / relative.parent / f"{relative.name}.md"

    def _record_job(self, source_hash: str, payload: dict[str, Any]) -> None:
        payload = {"recorded_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"), **payload}
        atomic_write_text(
            self.jobs_dir / f"{source_hash[:16]}.json",
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )

    def scan(self, requested: Iterable[str] | None = None) -> list[Path]:
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        ignored = set(self.config.get("ignore_names", []))
        if requested:
            selected: list[Path] = []
            for item in requested:
                candidate = (self.inbox / item).resolve()
                try:
                    candidate.relative_to(self.inbox)
                except ValueError as exc:
                    raise ValueError(f"路径必须位于 Inbox 内：{item}") from exc
                if candidate.is_file():
                    selected.append(candidate)
                elif candidate.is_dir():
                    selected.extend(path for path in candidate.rglob("*") if path.is_file())
                else:
                    raise FileNotFoundError(f"Inbox 中不存在：{item}")
            paths = selected
        else:
            paths = [path for path in self.inbox.rglob("*") if path.is_file()]
        return sorted(
            (path for path in paths if path.name not in ignored and not any(part.startswith(".") for part in path.relative_to(self.inbox).parts)),
            key=lambda path: path.relative_to(self.inbox).as_posix().casefold(),
        )

    def run(
        self,
        requested: Iterable[str] | None = None,
        *,
        dry_run: bool = False,
        ocr_enabled: bool | None = None,
    ) -> RunReport:
        report = RunReport()
        ocr = self.config.get("ocr_enabled", True) if ocr_enabled is None else ocr_enabled
        for source in self.scan(requested):
            key = self._source_key(source)
            kind = detect_kind(source)
            if not kind:
                report.unsupported += 1
                continue
            source_hash = sha256_file(source)
            previous = self.state["files"].get(key)
            if previous and previous.get("sha256") == source_hash:
                previous_output = self.root / previous.get("output", "")
                if previous_output.exists():
                    report.skipped += 1
                    continue
            if dry_run:
                report.converted += 1
                report.outputs.append(self._preferred_output(source).relative_to(self.root).as_posix())
                continue
            preferred = self._preferred_output(source)
            output = unique_output_path(preferred, source_hash)
            source_link = source.relative_to(self.root).as_posix()
            context = ConversionContext(
                root=self.root,
                app_dir=self.app_dir,
                source=source,
                output=output,
                source_sha256=source_hash,
                source_link=source_link,
                assets_dir=self.root / "Raw sources" / "assets" / "converted" / source_hash[:12],
                ocr_enabled=bool(ocr),
                ocr_languages=list(self.config.get("ocr_languages", ["zh-Hans", "en-US"])),
                pdf_ocr_dpi=int(self.config.get("pdf_ocr_dpi", 180)),
            )
            started = datetime.now(SHANGHAI)
            try:
                result = convert(kind, context)
                base_metadata: dict[str, object] = {
                    "type": "converted-source",
                    "status": "generated",
                    "source": f"[[{source_link}]]",
                    "source_file": source.name,
                    "source_sha256": source_hash,
                    "source_size": source.stat().st_size,
                    "media_type": media_type(source, kind),
                    "converted_at": started.isoformat(timespec="seconds"),
                    "converter": result.converter,
                    "conversion_version": __version__,
                    "warnings": result.warnings,
                }
                for metadata_key, value in result.metadata.items():
                    if value is not None:
                        base_metadata[f"conversion_{metadata_key}"] = value
                if kind == "markdown":
                    content = add_metadata_to_markdown(result.body, base_metadata)
                else:
                    content = render_frontmatter(base_metadata) + "\n" + result.body
                atomic_write_text(output, content)
                relative_output = output.relative_to(self.root).as_posix()
                self.state["files"][key] = {
                    "sha256": source_hash,
                    "size": source.stat().st_size,
                    "mtime_ns": source.stat().st_mtime_ns,
                    "kind": kind,
                    "output": relative_output,
                    "converter": result.converter,
                    "converted_at": started.isoformat(timespec="seconds"),
                    "warnings": result.warnings,
                }
                self._record_job(
                    source_hash,
                    {
                        "status": "converted",
                        "source": key,
                        "output": relative_output,
                        "kind": kind,
                        "converter": result.converter,
                        "warnings": result.warnings,
                    },
                )
                report.converted += 1
                report.outputs.append(relative_output)
            except Exception as exc:
                report.failed += 1
                report.failures.append({"source": key, "error": str(exc)})
                self._record_job(
                    source_hash,
                    {
                        "status": "failed",
                        "source": key,
                        "kind": kind,
                        "error": str(exc),
                        "traceback": traceback.format_exc(),
                    },
                )
            finally:
                self._save_state()
        return report

    def status(self) -> dict[str, Any]:
        sources = self.scan()
        supported = [path for path in sources if detect_kind(path)]
        unsupported = [path for path in sources if not detect_kind(path)]
        processed = 0
        changed = 0
        pending = 0
        for source in supported:
            key = self._source_key(source)
            previous = self.state["files"].get(key)
            if not previous:
                pending += 1
                continue
            if previous.get("size") == source.stat().st_size and previous.get("mtime_ns") == source.stat().st_mtime_ns:
                processed += 1
            else:
                changed += 1
        return {
            "inbox": self.inbox.relative_to(self.root).as_posix(),
            "output": self.output_dir.relative_to(self.root).as_posix(),
            "supported_files": len(supported),
            "processed": processed,
            "pending": pending,
            "changed": changed,
            "unsupported": [path.relative_to(self.inbox).as_posix() for path in unsupported],
        }
