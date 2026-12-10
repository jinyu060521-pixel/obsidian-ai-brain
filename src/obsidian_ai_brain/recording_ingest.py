"""Archive exported lecture transcripts and idempotently append course summaries.

Never reads browser cookies, OS keychains, or private platform credentials.
Operates exclusively on explicit local Markdown/text transcript exports.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from zoneinfo import ZoneInfo


DEFAULT_COURSES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("物理实验.md", ("基础物理实验", "物理实验", "Physics Lab")),
    ("英语写作.md", ("论说文写作", "英语写作", "Academic Writing")),
    ("深度学习.md", ("深度学习", "机器学习", "Deep Learning")),
    ("高等数学.md", ("高等数学", "高数", "数列", "极限", "Calculus")),
    ("普通化学.md", ("普通化学", "普化", "化学", "Chemistry")),
    ("普通物理.md", ("大学物理", "普通物理", "普物", "Physics")),
)
DEFAULT_TZ = "Asia/Shanghai"


def load_courses(config_path: Path | None) -> tuple[tuple[str, tuple[str, ...]], ...]:
    if not config_path or not config_path.is_file():
        return DEFAULT_COURSES
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    entries = raw.get("course_notes") or []
    return tuple((str(note), tuple(str(k) for k in keys)) for note, keys in entries) or DEFAULT_COURSES


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def clean_title(value: str) -> str:
    value = re.sub(r"[\r\n<>\[\]|#*`]+", " ", value).strip()
    return re.sub(r"\s+", " ", value)[:110] or "未命名录音"


def slug(value: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff-]+", "-", clean_title(value)).strip("-")[:80] or "transcript"


def infer_title(source: Path) -> str:
    if source.suffix.lower() == ".md":
        for line in source.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            if line.startswith("# "):
                return clean_title(line[2:])
    return clean_title(source.stem)


def route(title: str, notes_dir: Path, courses: tuple[tuple[str, tuple[str, ...]], ...]) -> Path:
    pending = notes_dir / "课程笔记.md"
    matches = [notes_dir / name for name, keys in courses if any(key.lower() in title.lower() for key in keys)]
    return matches[0] if len(matches) == 1 else pending


def read_state(state_path: Path) -> dict:
    if not state_path.exists():
        return {"version": 1, "records": {}}
    obj = json.loads(state_path.read_text(encoding="utf-8"))
    if obj.get("version") != 1 or not isinstance(obj.get("records"), dict):
        raise ValueError("Unsupported state.json format.")
    return obj


def atomic_write(path: Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def resolve_paths(vault: Path | None, runtime: Path | None) -> dict[str, Path]:
    env_vault = os.environ.get("OBSIDIAN_VAULT", "").strip()
    resolved_vault = (vault or (Path(env_vault) if env_vault else Path.cwd() / "example-vault")).expanduser().resolve()
    resolved_runtime = (runtime or (resolved_vault / ".runtime" / "recording-ingest")).expanduser().resolve()
    notes_dir = resolved_vault / "课程笔记"
    return {
        "vault": resolved_vault,
        "runtime": resolved_runtime,
        "state": resolved_runtime / "state.json",
        "backups": resolved_runtime / "note-backups",
        "inbox": resolved_runtime / "inbox",
        "archive": resolved_vault / "Raw sources" / "录音纪要归档",
        "notes": notes_dir,
        "pending": notes_dir / "课程笔记.md",
    }


def inventory(args: argparse.Namespace) -> dict:
    paths_cfg = resolve_paths(args.vault, args.runtime)
    courses = load_courses(args.courses_config)
    state = read_state(paths_cfg["state"])
    seen = {v.get("sha256") for v in state["records"].values()}
    files: list[Path] = []
    for folder in args.folders:
        p = Path(folder).expanduser()
        files.extend(p.glob("export_*.md"))
        files.extend(p.glob("export_*.txt"))
    if paths_cfg["inbox"].exists():
        files.extend(paths_cfg["inbox"].glob("*.md"))
        files.extend(paths_cfg["inbox"].glob("*.txt"))
    result = []
    for path in sorted(set(files), key=lambda item: (item.stat().st_mtime, item.name)):
        data = path.read_bytes()
        if not data.strip():
            continue
        title = infer_title(path)
        sha = digest(data)
        result.append(
            {
                "path": str(path),
                "title": title,
                "sha256": sha,
                "course": route(title, paths_cfg["notes"], courses).name,
                "processed": sha in seen,
            }
        )
    return {"items": result}


def ingest(args: argparse.Namespace) -> dict:
    paths_cfg = resolve_paths(args.vault, args.runtime)
    courses = load_courses(args.courses_config)
    tz = ZoneInfo(args.tz)

    source = Path(args.source).expanduser().resolve(strict=True)
    if source.suffix.lower() not in {".md", ".txt"}:
        raise ValueError("source must be a Markdown (.md) or text (.txt) export.")
    data = source.read_bytes()
    if not data.strip():
        raise ValueError("source export is empty.")
    summary = Path(args.summary_file).expanduser().resolve(strict=True).read_text(encoding="utf-8").strip()
    if len(summary) < 30:
        raise ValueError("summary must contain at least 30 characters.")

    title = clean_title(args.title or infer_title(source))
    sha = digest(data)
    record_id = args.record_id.strip() if args.record_id else f"sha256:{sha}"
    if not re.fullmatch(r"[A-Za-z0-9:_-]{8,160}", record_id):
        raise ValueError("record-id must match [A-Za-z0-9:_-]{8,160}.")
    marker = f"<!-- qwen-record:{record_id} sha256:{sha} -->"

    destination = route(title, paths_cfg["notes"], courses)
    if args.course:
        requested = (paths_cfg["notes"] / Path(args.course).name).resolve()
        allowed = { (paths_cfg["notes"] / name).resolve() for name, _ in courses } | { paths_cfg["pending"].resolve() }
        if requested not in allowed:
            raise ValueError("course must match a configured course note filename.")
        destination = requested

    recorded = args.recorded or "待核对"
    if recorded != "待核对" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", recorded):
        raise ValueError("recorded must be YYYY-MM-DD.")

    export_date = datetime.fromtimestamp(source.stat().st_mtime, tz).date().isoformat()
    archive_name = f"{export_date} {slug(title)}--{sha[:12]}{source.suffix.lower()}"
    archived = paths_cfg["archive"] / archive_name
    rel_archive = archived.relative_to(paths_cfg["vault"]).with_suffix("").as_posix()
    link = f"[[{rel_archive}|录音原文]]"

    url = args.source_url.strip() if args.source_url else ""
    if url and (not url.startswith("https://") or any(ch.isspace() for ch in url)):
        raise ValueError("source-url must be a valid https:// URL without whitespace.")

    lines = [
        f"## 录音纪要｜{title}（整理于 {datetime.now(tz).date().isoformat()}）",
        marker,
        "> [!warning] AI 待核对",
        f"> 来源：{link}" + (f" · [原始链接]({url})" if url else ""),
        f"> 录音日期：{recorded} · 整理依据：{args.summary_origin}",
        "",
        summary,
        "",
    ]
    block = "\n".join(lines)

    paths_cfg["runtime"].mkdir(parents=True, exist_ok=True)
    with (paths_cfg["runtime"] / ".ingest.lock").open("w", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        state = read_state(paths_cfg["state"])
        previous = state["records"].get(record_id)
        if previous and previous.get("sha256") != sha:
            raise ValueError("record_id already maps to different source content.")
        if previous or sha in {v.get("sha256") for v in state["records"].values()}:
            return {"status": "duplicate", "record_id": record_id}

        old = destination.read_text(encoding="utf-8") if destination.exists() else ""
        if marker in old:
            state["records"][record_id] = {"sha256": sha, "note": str(destination), "archive": str(archived)}
            if not args.dry_run:
                atomic_write(paths_cfg["state"], json.dumps(state, ensure_ascii=False, indent=2) + "\n")
            return {"status": "already-in-note", "note": str(destination)}

        if args.dry_run:
            return {"status": "preview", "note": str(destination), "archive": str(archived), "block": block}

        paths_cfg["archive"].mkdir(parents=True, exist_ok=True)
        if archived.exists() and archived.read_bytes() != data:
            raise ValueError("Archive path collision with different content.")
        if not archived.exists():
            archived.write_bytes(data)

        paths_cfg["backups"].mkdir(parents=True, exist_ok=True)
        if destination.exists():
            stamp = datetime.now(tz).strftime("%Y%m%d-%H%M%S-%f")
            shutil.copy2(destination, paths_cfg["backups"] / f"{stamp}-{destination.name}")

        updated = old.rstrip("\n") + ("\n\n" if old.strip() else "") + block + "\n"
        atomic_write(destination, updated)
        state["records"][record_id] = {
            "sha256": sha,
            "title": title,
            "recorded": recorded,
            "note": str(destination),
            "archive": str(archived),
            "source_url": url,
            "processed_at": datetime.now(tz).isoformat(timespec="seconds"),
        }
        atomic_write(paths_cfg["state"], json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        return {"status": "written", "note": str(destination), "archive": str(archived)}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", type=Path, default=None, help="Obsidian vault root")
    parser.add_argument("--runtime", type=Path, default=None, help="Runtime state/backups directory")
    parser.add_argument("--courses-config", type=Path, default=None, help="JSON config defining course_notes")
    parser.add_argument("--tz", default=DEFAULT_TZ, help="IANA timezone name")
    sub = parser.add_subparsers(dest="command", required=True)

    inv = sub.add_parser("inventory", help="Scan candidate transcript exports")
    inv.add_argument("folders", nargs="*", default=[])

    add = sub.add_parser("ingest", help="Archive export and append summary idempotently")
    add.add_argument("--source", required=True)
    add.add_argument("--summary-file", required=True)
    add.add_argument("--title")
    add.add_argument("--record-id")
    add.add_argument("--recorded")
    add.add_argument("--source-url")
    add.add_argument("--course", help="Target course note filename inside 课程笔记/, e.g. 高等数学.md")
    add.add_argument("--summary-origin", default="AI 根据原文总结")
    add.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    payload = inventory(args) if args.command == "inventory" else ingest(args)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
