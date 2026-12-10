"""Append verified chat summaries to Obsidian daily notes without altering user content."""
from __future__ import annotations

import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from zoneinfo import ZoneInfo


DEFAULT_HEADING = "## 聊天摘要（Codex 与 ChatGPT）"
DEFAULT_TZ = "Asia/Shanghai"


def default_vault_path() -> Path:
    env_vault = os.environ.get("OBSIDIAN_VAULT", "").strip()
    if env_vault:
        return Path(env_vault).expanduser().resolve()
    return (Path.cwd() / "example-vault").resolve()


def local_date(timestamp: str, tz_name: str = DEFAULT_TZ) -> str:
    tz = ZoneInfo(tz_name)
    dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Timestamp must include timezone offset or 'Z'.")
    return dt.astimezone(tz).date().isoformat()


def atomic_json(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def render_summary(body: str) -> str:
    """Wrap new summary bodies in folded callouts while keeping historic entries untouched."""
    body = body.strip()
    if re.match(r"^> \[!(?:info|note|summary)\]-", body):
        return body + "\n"
    first = next((line.strip() for line in body.splitlines() if line.strip()), "聊天摘要")
    title = re.sub(r"^#{1,6}\s*", "", first)
    return "> [!info]- " + title + "\n" + "\n".join("> " + line for line in body.splitlines()) + "\n"


def apply_batch(
    batch: dict,
    vault: Path | None = None,
    runtime: Path | None = None,
    *,
    heading: str = DEFAULT_HEADING,
    tz_name: str = DEFAULT_TZ,
) -> dict:
    vault_dir = (vault or default_vault_path()).expanduser().resolve()
    runtime_dir = (runtime or (vault_dir / ".runtime" / "daily-summary")).expanduser().resolve()
    tz = ZoneInfo(tz_name)

    runtime_dir.mkdir(parents=True, exist_ok=True)
    with (runtime_dir / "writer.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state_path = runtime_dir / "state.json"
        state = (
            json.loads(state_path.read_text(encoding="utf-8"))
            if state_path.exists()
            else {"processed_keys": []}
        )
        local_date(batch["scan_end"], tz_name)
        if state.get("last_scan_end") and (
            datetime.fromisoformat(batch["scan_end"].replace("Z", "+00:00"))
            < datetime.fromisoformat(state["last_scan_end"].replace("Z", "+00:00"))
        ):
            raise ValueError("Stale batch must not roll back the scan checkpoint.")

        seen = set(state.get("processed_keys", []))
        grouped: dict[str, list[tuple[str, str, set[str]]]] = {}
        for entry in batch["entries"]:
            day = entry["date"]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                raise ValueError("Invalid note date; expected YYYY-MM-DD.")
            datetime.strptime(day, "%Y-%m-%d")
            keys = set(entry["keys"])
            if not keys or not entry["body"].strip():
                raise ValueError("Entry requires non-empty source keys and summary body.")
            if not entry["timestamps"]:
                raise ValueError("Entry requires source timestamps.")
            if any(local_date(ts, tz_name) != day for ts in entry["timestamps"]):
                raise ValueError("Entry crosses local dates; split by local calendar date before writing.")
            if keys <= seen:
                continue
            if keys & seen:
                raise ValueError("Mixed processed and new keys; summarize only new sources.")
            marker_id = hashlib.sha256("\n".join(sorted(keys)).encode("utf-8")).hexdigest()
            marker = f"<!-- chat-summary:{marker_id} -->"
            block = marker + "\n" + render_summary(entry["body"])
            grouped.setdefault(day, []).append((marker, block, keys))
            seen.update(keys)

        written: list[str] = []
        template_path = vault_dir / "Templates" / "每日笔记模板.md"
        for day, blocks in grouped.items():
            note_path = vault_dir / "Daily notes" / f"{day}.md"
            existing = note_path.read_text(encoding="utf-8") if note_path.exists() else None
            if existing is not None:
                original = existing
            elif template_path.exists():
                original = template_path.read_text(encoding="utf-8").replace("{{date}}", day)
            else:
                original = f"# {day}\n\n"

            content = original
            if heading not in content:
                content = content.rstrip() + "\n\n" + heading + "\n"
            start = content.index(heading) + len(heading)
            following = re.search(r"^## ", content[start:], flags=re.M)
            end = start + following.start() if following else len(content)

            additions = [block for marker, block, _ in blocks if marker not in content]
            if additions:
                content = content[:end].rstrip() + "\n\n" + "\n".join(additions) + "\n" + content[end:]
                if existing is not None:
                    backup_dir = runtime_dir / "backups"
                    backup_dir.mkdir(exist_ok=True)
                    digest = hashlib.sha256(existing.encode("utf-8")).hexdigest()[:16]
                    snapshot = backup_dir / f"{day}-{digest}.md"
                    if not snapshot.exists():
                        snapshot.write_text(existing, encoding="utf-8")
                note_path.parent.mkdir(parents=True, exist_ok=True)
                if (note_path.read_text(encoding="utf-8") if note_path.exists() else None) != existing:
                    raise RuntimeError("Daily note changed concurrently; retry batch.")
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile(
                        mode="w",
                        encoding="utf-8",
                        dir=note_path.parent,
                        prefix=".chat-summary-",
                        delete=False,
                    ) as output:
                        temporary = Path(output.name)
                        output.write(content)
                        output.flush()
                        os.fsync(output.fileno())
                    if (note_path.read_text(encoding="utf-8") if note_path.exists() else None) != existing:
                        raise RuntimeError("Daily note changed concurrently; retry batch.")
                    os.chmod(temporary, note_path.stat().st_mode & 0o777 if note_path.exists() else 0o644)
                    os.replace(temporary, note_path)
                finally:
                    if temporary is not None and temporary.exists():
                        temporary.unlink()
                if note_path.read_text(encoding="utf-8") != content:
                    raise IOError("Daily note readback mismatch.")
                written.append(str(note_path))

            verified = note_path.read_text(encoding="utf-8")
            if not all(marker in verified for marker, _, _ in blocks):
                raise IOError("Summary marker verification failed.")

        state.update(
            {
                "processed_keys": sorted(seen),
                "last_scan_end": batch["scan_end"],
                "pending": batch.get("pending", []),
                "coverage": batch.get("coverage", {}),
                "last_verified_at": datetime.now(tz).isoformat(timespec="seconds"),
            }
        )
        atomic_json(state_path, state)
        return {"written": written, "processed_keys": len(seen), "pending": state["pending"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path, help="Path to verified summary batch JSON file")
    parser.add_argument("--vault", type=Path, default=None, help="Obsidian vault root")
    parser.add_argument("--runtime", type=Path, default=None, help="State/backup runtime directory")
    parser.add_argument("--heading", default=DEFAULT_HEADING, help="Target level-2 heading")
    parser.add_argument("--tz", default=DEFAULT_TZ, help="IANA timezone name (default: Asia/Shanghai)")
    args = parser.parse_args(argv)
    result = apply_batch(
        json.loads(args.batch.read_text(encoding="utf-8")),
        vault=args.vault,
        runtime=args.runtime,
        heading=args.heading,
        tz_name=args.tz,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
