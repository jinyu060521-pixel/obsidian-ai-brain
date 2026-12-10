# obsidian-ai-brain

A local-first toolkit for maintaining an **Obsidian Second Brain** without sacrificing provenance, manual user notes, or privacy.

Rather than letting AI agents freely rewrite your personal Markdown vault or scrape private browser sessions, `obsidian-ai-brain` combines four focused, idempotent pipelines with a template `AGENTS.md` operating protocol and `Daily Route.base` spaced-review dashboard:

## Architecture

| Module / CLI | Responsibility | Core Guarantees |
| --- | --- | --- |
| `obsidian-daily-summary` (`daily_summary.py`) | Append verified AI chat summaries into `Daily notes/YYYY-MM-DD.md` | Cross-midnight local TZ attribution, `fcntl.flock`, temp-file + `os.fsync` atomic replace, readback snapshots, keeps user todos & prose untouched |
| `obsidian-recording-ingest` (`recording_ingest.py`) | Archive local `.md`/`.txt` lecture transcript exports into `Raw sources/` and append structured course notes | Zero cookie/keychain scraping, course keyword routing, SHA-256 markers for crash-safe idempotent replay |
| `obsidian-chat-brain` (`chat_brain.py`) | Archive Codex CLI JSONL/ZST sessions & ChatGPT export ZIPs into Markdown + SQLite FTS5 index (`redact.py`) | Pure stdlib, CJK character-spaced FTS5 search, redacts API keys/JWTs/CN IDs/phones/bank cards before writing |
| `obsidian-inbox-convert` (`inbox_markdown/`) | Convert `Raw sources/Inbox/` (PDF, DOCX, PPTX, XLSX, HTML, EPUB, TXT, images) to traceable Markdown | Uses macOS Apple Vision OCR for scanned PDFs/images, never overwrites previous conversions on source edit |
| `example-vault/` | Starter Obsidian vault structure | Generalized `AGENTS.md` protocol + Obsidian Bases `Daily Route.base` spaced-review view (`Today`, `1d`, `7d`) |

## Installation

Core writers (`redact`, `daily_summary`, `recording_ingest`, `chat_brain`) use **only the Python standard library** (Python `>=3.11`), while `obsidian-inbox-convert` and the full test suite use the `inbox` and `dev` extras:

```bash
uv venv
uv pip install -e .

# Required for obsidian-inbox-convert (PDF/DOCX/PPTX/XLSX/HTML) and the full test suite:
uv pip install -e ".[inbox,dev]"
```

All commands below invoke `.venv/bin/python` directly (or the installed CLI entrypoints such as `.venv/bin/obsidian-inbox-convert`), so activating the virtual environment is optional.

## Quick Start

### 1. Daily Chat Summary Writer

Use the included sample batch ([examples/batch.json](examples/batch.json)) to append a verified summary cleanly into `example-vault` (copy `example-vault/` first if you want to keep the template pristine):

```bash
.venv/bin/python -m obsidian_ai_brain.daily_summary examples/batch.json \
  --vault ./example-vault \
  --tz Asia/Shanghai
```

- Entries whose UTC timestamps cross local midnight are validated against their target `Daily notes/YYYY-MM-DD.md` date.
- New summaries are wrapped in collapsible Obsidian callouts (`> [!info]- ...`) with `<!-- chat-summary:<sha256> -->` markers so replays are byte-identical no-ops.

### 2. Lecture Recording Transcript Ingester

Archive the included sample transcript ([examples/transcript.md](examples/transcript.md)) and reviewed summary ([examples/summary.md](examples/summary.md)) into a course note:

```bash
.venv/bin/python -m obsidian_ai_brain.recording_ingest \
  --vault ./example-vault \
  --courses-config ./topics.example.json \
  ingest \
  --source examples/transcript.md \
  --summary-file examples/summary.md \
  --summary-origin "AI summary from transcript"
```

### 3. Cross-Platform AI Chat Archiver & FTS5 Search (`chat_brain`)

```bash
# Import Codex sessions (std-lib only; redacted via redact.py before disk write)
.venv/bin/python -m obsidian_ai_brain.chat_brain \
  --root ./brain-data --topics-config ./topics.example.json \
  import-codex --codex-home ~/.codex

# Import official ChatGPT export ZIP / conversations.json
.venv/bin/python -m obsidian_ai_brain.chat_brain \
  --root ./brain-data import-chatgpt --input ./chatgpt-export

# Search Chinese or English terms via SQLite FTS5
.venv/bin/python -m obsidian_ai_brain.chat_brain \
  --root ./brain-data search "Faraday"
```

### 4. Universal Inbox to Markdown Converter (with macOS Vision OCR)

Make sure the `inbox` dependencies (`pdfplumber`, `python-docx`, `python-pptx`, `openpyxl`, `beautifulsoup4`, `markdownify`, `Pillow`) are installed into `.venv` first:

```bash
uv pip install -e ".[inbox]"
```

Drop PDF, DOCX, PPTX, XLSX, HTML, EPUB, or image files into `example-vault/Raw sources/Inbox/` and convert:

```bash
.venv/bin/python -m obsidian_ai_brain.inbox_markdown \
  --root ./example-vault
# Or use the installed console entrypoint:
.venv/bin/obsidian-inbox-convert --root ./example-vault
```

- Pass `--status` to inspect pending vs changed files, `--dry-run` to preview, or `--no-ocr` to skip Apple Vision OCR.

## Running Tests

```bash
# Pure stdlib suites (redact, chat_brain, daily_summary, recording_ingest)
.venv/bin/python -m unittest \
  tests/test_redact_and_brain.py \
  tests/test_daily_summary.py \
  tests/test_recording_ingest.py -v

# Full Inbox -> Markdown + Vision OCR suite (requires uv pip install -e ".[inbox,dev]")
.venv/bin/python -m unittest tests/test_inbox_markdown.py -v
```

## License

[Apache-2.0](LICENSE)
