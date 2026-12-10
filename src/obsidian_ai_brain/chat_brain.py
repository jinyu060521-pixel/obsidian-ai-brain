#!/usr/bin/env python3
"""Local cross-platform AI conversation archiver & SQLite FTS5 search.

Pure Python standard library (Python 3.14+ optional compression.zstd support).
Never modifies source files; redacts credentials/PII before writing or indexing.
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import zipfile

try:
    from compression import zstd
except ImportError:
    zstd = None

from obsidian_ai_brain.redact import redact


TZ_SHANGHAI = dt.timezone(dt.timedelta(hours=8))
TOOL_TRUNCATE_CHARS = 2000

DEFAULT_TOPIC_RULES: list[tuple[str, list[str]]] = [
    ("Physics", ["physics", "electromagnetism", "mechanics", "quantum", "物理", "电磁", "力学"]),
    ("Mathematics", ["calculus", "linear algebra", "limit", "integral", "数学", "微积分", "级数"]),
    ("Chemistry", ["chemistry", "thermodynamics", "orbital", "equilibrium", "化学", "热力学", "平衡"]),
    ("Machine Learning", ["deep learning", "neural", "svm", "gradient", "transformer", "深度学习", "机器学习"]),
    ("Obsidian & PKM", ["obsidian", "second brain", "wiki", "daily notes", "markdown", "第二大脑", "知识库"]),
    ("AI Engineering", ["mcp", "codex", "chatgpt", "claude", "python", "sqlite", "fts5", "oauth", "github"]),
]

DEFAULT_PROJECT_ALIASES: list[tuple[str, str]] = [
    ("obsidian-ai-brain", "Obsidian-AI-Brain"),
    ("study-materials-mcp", "Study-Materials-MCP"),
    ("Second Brain", "Obsidian-Vault"),
]


def load_routing_rules(
    kb_root: Path, topics_config: Path | None = None
) -> tuple[list[tuple[str, list[str]]], list[tuple[str, str]]]:
    candidates = [topics_config] if topics_config else []
    candidates.extend([kb_root / "topics.json", kb_root / "topics.example.json"])
    for path in candidates:
        if path and path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            t_rules = [(str(name), [str(k) for k in kws]) for name, kws in (raw.get("topic_rules") or [])]
            p_aliases = [(str(needle), str(label)) for needle, label in (raw.get("project_aliases") or [])]
            return t_rules or DEFAULT_TOPIC_RULES, p_aliases or DEFAULT_PROJECT_ALIASES
    return DEFAULT_TOPIC_RULES, DEFAULT_PROJECT_ALIASES


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ts_to_iso(ts) -> str:
    if ts is None or ts == "":
        return ""
    if isinstance(ts, str):
        try:
            d = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
            return d.astimezone(TZ_SHANGHAI).strftime("%Y-%m-%d %H:%M:%S+08:00")
        except Exception:
            return ts
    try:
        val = float(ts)
        if val > 1e12:
            val /= 1000.0
        d = dt.datetime.fromtimestamp(val, tz=TZ_SHANGHAI)
        return d.strftime("%Y-%m-%d %H:%M:%S+08:00")
    except Exception:
        return str(ts)


def slugify(text: str, max_len: int = 48) -> str:
    if not text:
        return "untitled"
    text = text.strip().splitlines()[0]
    text = re.sub(r'[\\/:*?"<>|\s]+', "-", text)
    text = re.sub(r"-+", "-", text).strip("-.")
    return (text[:max_len].rstrip("-.") or "untitled")


def classify_project(cwd: str, aliases: list[tuple[str, str]]) -> str:
    if not cwd:
        return "General"
    for needle, label in aliases:
        if needle in cwd:
            return label
    return Path(cwd).name or "General"


def classify_topics(
    title: str, cwd: str, sample_text: str, topic_rules: list[tuple[str, list[str]]]
) -> list[str]:
    hay = f"{title}\n{cwd}\n{sample_text[:3000]}".lower()
    matched = [topic for topic, kws in topic_rules if any(k.lower() in hay for k in kws)]
    return matched or ["Uncategorized"]


def cjk_segment(text: str) -> str:
    """Space-separate CJK codepoints so SQLite FTS5 unicode61 indexes Chinese & English together."""
    if not text:
        return ""
    return re.sub(r"([\u4e00-\u9fff\u3400-\u4dbf])", r" \1 ", text)


def fts_query_prepare(query: str) -> str:
    parts = re.findall(r'"[^"]+"|\S+', query.strip())
    out = []
    for p in parts:
        raw = p.strip('"')
        if re.search(r"[\u4e00-\u9fff\u3400-\u4dbf]", raw):
            seg = " ".join(cjk_segment(raw).split())
            out.append(f'"{seg}"')
        else:
            clean = re.sub(r'["*()]', "", raw)
            if clean:
                out.append(f'"{clean}"')
    return " AND ".join(out) if out else query


def truncate(text: str, limit: int = TOOL_TRUNCATE_CHARS) -> tuple[str, bool]:
    if not text or len(text) <= limit:
        return text or "", False
    return text[:limit] + f"\n\n... [truncated {len(text) - limit} chars; see original rollout]", True


def yaml_escape(val) -> str:
    if val is None:
        return '""'
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{s}"'


def extract_uuid_from_filename(name: str) -> str:
    matches = re.findall(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", name)
    return matches[-1] if matches else ""


def is_injected_user_prompt(text: str) -> str:
    t = text.lstrip()
    if t.startswith("# AGENTS.md instructions") or "<INSTRUCTIONS>" in t[:200]:
        return "AGENTS.md Context"
    if t.startswith("<environment_context>") or t.startswith("<permissions instructions>"):
        return "Environment Context"
    if t.startswith("<collaboration_mode>") or t.startswith("<turn_aborted>"):
        return "Session Control"
    if t.startswith("<skill>") or t.startswith("# Skill:"):
        return "Skill Injection"
    return ""


def load_manifest(kb_root: Path) -> dict[str, dict]:
    p = kb_root / "08-index" / "manifest.jsonl"
    out = {}
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            out[rec["source_path"]] = rec
    return out


def save_manifest(kb_root: Path, manifest: dict[str, dict]) -> None:
    p = kb_root / "08-index" / "manifest.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as f:
        for k in sorted(manifest.keys()):
            f.write(json.dumps(manifest[k], ensure_ascii=False) + "\n")


def load_codex_metadata(codex_home: Path) -> tuple[dict, dict]:
    threads = {}
    spawn_parents = {}
    index_titles = {}

    state_db = codex_home / "state_5.sqlite"
    if state_db.exists():
        conn = sqlite3.connect(f"file:{state_db}?immutable=1", uri=True)
        conn.row_factory = sqlite3.Row
        for r in conn.execute(
            "SELECT id, rollout_path, created_at, updated_at, source, thread_source, "
            "model_provider, cwd, title, archived, model, git_branch, "
            "attached_thread_parent_id, name, preview FROM threads"
        ):
            d = dict(r)
            parent_id = d.get("attached_thread_parent_id") or ""
            src = d.get("source") or ""
            if not parent_id and "parent_thread_id" in src:
                try:
                    so = json.loads(src)
                    parent_id = so.get("subagent", {}).get("thread_spawn", {}).get("parent_thread_id", "")
                except Exception:
                    pass
            d["parent_id"] = parent_id
            threads[d["id"]] = d
        try:
            for r in conn.execute("SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges"):
                spawn_parents[r["child_thread_id"]] = r["parent_thread_id"]
        except Exception:
            pass
        conn.close()

    idx_file = codex_home / "session_index.jsonl"
    if idx_file.exists():
        for line in idx_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
                if obj.get("id") and obj.get("thread_name"):
                    index_titles[obj["id"]] = obj["thread_name"]
            except Exception:
                pass

    for cid, pid in spawn_parents.items():
        if cid in threads and not threads[cid].get("parent_id"):
            threads[cid]["parent_id"] = pid

    return threads, index_titles


def parse_codex_rollout(
    file_path: Path,
    meta_map: dict,
    index_titles: dict,
    redaction_log: list,
    topic_rules: list[tuple[str, list[str]]],
    project_aliases: list[tuple[str, str]],
) -> dict:
    raw = file_path.read_bytes()
    src_sha = sha256_bytes(raw)
    if file_path.suffix == ".zst":
        if zstd is None:
            raise RuntimeError("Python 3.14 compression.zstd is required to read .jsonl.zst")
        text_bytes = zstd.decompress(raw)
    else:
        text_bytes = raw

    lines = text_bytes.decode("utf-8", errors="replace").split("\n")
    type_counts: collections.Counter = collections.Counter()
    session_meta = {}
    cwds = []
    models = []
    entries = []
    attachments = []
    compactions = 0
    aborts = 0
    bad_lines = 0
    first_ts = ""
    last_ts = ""
    sample_user_texts = []

    for idx, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            bad_lines += 1
            continue

        otype = obj.get("type", "unknown")
        payload = obj.get("payload")
        ptype = payload.get("type") if isinstance(payload, dict) else None
        prole = payload.get("role") if isinstance(payload, dict) else None
        ordinal = obj.get("ordinal", idx)
        ts = ts_to_iso(obj.get("timestamp"))
        if ts:
            if not first_ts:
                first_ts = ts
            last_ts = ts

        key = f"{otype}" + (f".{ptype}" if ptype else "") + (f"({prole})" if prole else "")
        type_counts[key] += 1

        if otype == "session_meta" and isinstance(payload, dict):
            if not session_meta:
                session_meta = payload
            if payload.get("cwd") and payload["cwd"] not in cwds:
                cwds.append(payload["cwd"])
            continue

        if otype == "turn_context" and isinstance(payload, dict):
            if payload.get("cwd") and payload["cwd"] not in cwds:
                cwds.append(payload["cwd"])
            if payload.get("model") and payload["model"] not in models:
                models.append(payload["model"])
            continue

        if otype == "compacted":
            compactions += 1
            entries.append({
                "ordinal": ordinal, "ts": ts, "kind": "compaction", "role": "system",
                "label": "Compaction Point",
                "body": "Conversation context compacted here.",
                "collapsible": False,
            })
            continue

        if otype == "response_item" and isinstance(payload, dict):
            if ptype == "message":
                parts = []
                for c in payload.get("content") or []:
                    ct = c.get("type")
                    if ct in ("input_text", "output_text", "text") and c.get("text"):
                        parts.append(c["text"])
                    elif ct == "input_image":
                        img_url = c.get("image_url", "")
                        desc = (
                            f"[Attachment: input_image data-uri len={len(img_url)}]"
                            if isinstance(img_url, str) and img_url.startswith("data:")
                            else f"[Attachment: input_image {str(img_url)[:120]}]"
                        )
                        parts.append(desc)
                        attachments.append({"ordinal": ordinal, "type": "input_image", "info": desc})
                    else:
                        parts.append(f"[{ct or 'content'}]")
                body = "\n\n".join(parts).strip()
                if not body:
                    continue
                if prole == "user":
                    inj = is_injected_user_prompt(body)
                    if inj:
                        t_body, _ = truncate(body, TOOL_TRUNCATE_CHARS)
                        entries.append({
                            "ordinal": ordinal, "ts": ts, "kind": "injected_context", "role": "system",
                            "label": f"{inj} (ordinal {ordinal})", "body": t_body, "collapsible": True,
                        })
                    else:
                        sample_user_texts.append(body[:600])
                        entries.append({
                            "ordinal": ordinal, "ts": ts, "kind": "message", "role": "user",
                            "label": "User", "body": body, "collapsible": False,
                        })
                elif prole == "assistant":
                    entries.append({
                        "ordinal": ordinal, "ts": ts, "kind": "message", "role": "assistant",
                        "label": "Assistant", "body": body, "collapsible": False,
                    })
                else:
                    t_body, _ = truncate(body, TOOL_TRUNCATE_CHARS)
                    entries.append({
                        "ordinal": ordinal, "ts": ts, "kind": "developer_message", "role": prole or "developer",
                        "label": f"Developer/System ({prole}, ordinal {ordinal})", "body": t_body, "collapsible": True,
                    })
            elif ptype == "agent_message":
                txt = payload.get("text") or ""
                if not txt and isinstance(payload.get("content"), list):
                    txt = "\n".join(c.get("text", "") for c in payload["content"] if isinstance(c, dict))
                if txt.strip():
                    entries.append({
                        "ordinal": ordinal, "ts": ts, "kind": "message", "role": "assistant",
                        "label": "Assistant", "body": txt.strip(), "collapsible": False,
                    })
            elif ptype in ("function_call", "custom_tool_call", "web_search_call"):
                tname = payload.get("name") or ptype
                args = payload.get("arguments") or payload.get("input") or payload.get("action") or ""
                if not isinstance(args, str):
                    args = json.dumps(args, ensure_ascii=False)
                t_args, _ = truncate(args, TOOL_TRUNCATE_CHARS)
                entries.append({
                    "ordinal": ordinal, "ts": ts, "kind": "tool_call", "role": "tool",
                    "label": f"Tool Call: `{tname}` (ordinal {ordinal})", "body": t_args, "collapsible": True,
                })
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                tname = payload.get("name") or payload.get("call_id") or "tool"
                out = payload.get("output") or ""
                if not isinstance(out, str):
                    out = json.dumps(out, ensure_ascii=False)
                t_out, _ = truncate(out, TOOL_TRUNCATE_CHARS)
                entries.append({
                    "ordinal": ordinal, "ts": ts, "kind": "tool_output", "role": "tool",
                    "label": f"Tool Output: `{tname}` (ordinal {ordinal})", "body": t_out, "collapsible": True,
                })
            continue

        if otype == "event_msg" and isinstance(payload, dict) and ptype == "turn_aborted":
            aborts += 1
            reason = payload.get("reason") or "aborted"
            entries.append({
                "ordinal": ordinal, "ts": ts, "kind": "abort", "role": "system",
                "label": f"Turn aborted ({reason})", "body": f"Turn aborted: `{reason}` (ordinal {ordinal})",
                "collapsible": False,
            })

    fname_uuid = extract_uuid_from_filename(file_path.name)
    meta_id = session_meta.get("id") or ""
    meta_root_sid = session_meta.get("session_id") or ""
    sid = (fname_uuid if fname_uuid in meta_map else "") or meta_id or fname_uuid or meta_root_sid or src_sha[:16]
    tmeta = meta_map.get(sid, {})
    cwd = tmeta.get("cwd") or (cwds[0] if cwds else "")
    title = (
        tmeta.get("name")
        or index_titles.get(sid)
        or tmeta.get("title")
        or (sample_user_texts[0].splitlines()[0][:80] if sample_user_texts else "")
        or file_path.stem
    )
    title = " ".join(title.split())[:120]
    created_at = ts_to_iso(tmeta.get("created_at") or session_meta.get("timestamp") or first_ts)
    updated_at = ts_to_iso(tmeta.get("updated_at") or last_ts or created_at)
    archived = bool(tmeta.get("archived")) or ("archived_sessions" in str(file_path))
    parent_id = tmeta.get("parent_id") or (meta_root_sid if meta_root_sid and meta_root_sid != sid else "")
    thread_source = tmeta.get("thread_source") or session_meta.get("thread_source") or "user"
    model_provider = tmeta.get("model_provider") or session_meta.get("model_provider") or "openai"
    model = tmeta.get("model") or (models[0] if models else "")
    is_branch = bool(parent_id) or thread_source in ("subagent", "guardian_review")
    in_state_db = sid in meta_map

    clean_title, t_hits = redact(title)
    file_hits: collections.Counter = collections.Counter(t_hits)
    clean_entries = []
    for e in entries:
        cb, h = redact(e["body"])
        file_hits.update(h)
        ce = dict(e)
        ce["body"] = cb
        clean_entries.append(ce)

    if file_hits:
        for rule, cnt in sorted(file_hits.items()):
            redaction_log.append((str(file_path), rule, cnt))

    sample_text = "\n".join(e["body"][:400] for e in clean_entries if e["kind"] == "message" and e["role"] == "user")
    return {
        "id": sid,
        "platform": "codex",
        "kind": thread_source if is_branch else "session",
        "is_branch": is_branch,
        "in_state_db": in_state_db,
        "title": clean_title,
        "created_at": created_at,
        "updated_at": updated_at,
        "cwd": cwd,
        "all_cwds": cwds,
        "project": classify_project(cwd, project_aliases),
        "topics": classify_topics(clean_title, cwd, sample_text, topic_rules),
        "archived": archived,
        "parent_id": parent_id,
        "model_provider": model_provider,
        "model": model,
        "source_path": str(file_path),
        "source_sha256": src_sha,
        "entries": clean_entries,
        "attachments": attachments,
        "compactions": compactions,
        "aborts": aborts,
        "type_counts": dict(type_counts),
        "total_lines": sum(type_counts.values()) + bad_lines,
        "bad_lines": bad_lines,
        "message_count": sum(1 for e in clean_entries if e["kind"] == "message"),
        "tool_call_count": sum(
            1 for e in clean_entries if e["kind"] in ("tool_call", "file_change", "image_generation", "subagent_activity")
        ),
        "redaction_count": sum(file_hits.values()),
    }


def render_session_markdown(rec: dict, child_links: list[tuple[str, str, str]] | None = None) -> str:
    fm = [
        "---",
        f"id: {yaml_escape(rec['id'])}",
        f"platform: {yaml_escape(rec['platform'])}",
        f"kind: {yaml_escape(rec['kind'])}",
        f"title: {yaml_escape(rec['title'])}",
        f"created: {yaml_escape(rec['created_at'])}",
        f"updated: {yaml_escape(rec['updated_at'])}",
        f"cwd: {yaml_escape(rec['cwd'])}",
        f"project: {yaml_escape(rec['project'])}",
        f"archived: {yaml_escape(rec.get('archived', False))}",
        f"parent_id: {yaml_escape(rec.get('parent_id', ''))}",
        f"message_count: {rec['message_count']}",
        f"redactions: {rec['redaction_count']}",
        f"source_sha256: {yaml_escape(rec['source_sha256'])}",
        "topics:",
    ]
    for t in rec["topics"]:
        fm.append(f"  - {yaml_escape(t)}")
    fm.append("---\n")

    out = ["\n".join(fm), f"# {rec['title']}\n"]
    out.append("## 对话记录\n")
    for e in rec["entries"]:
        ts_part = f" · {e['ts']}" if e.get("ts") else ""
        if e["kind"] == "message":
            icon = "👤" if e["role"] == "user" else "🤖"
            out.append(f"### {icon} {e['label']}{ts_part} (ordinal {e['ordinal']})\n")
            out.append(e["body"] + "\n")
        elif e["collapsible"]:
            safe_body = e["body"].replace("```", "` ` `")
            out.append(f"<details>\n<summary>{e['label']}{ts_part}</summary>\n\n```\n{safe_body}\n```\n\n</details>\n")
        else:
            out.append(f"> **{e['label']}**{ts_part} — {e['body']}\n")
    if child_links:
        out.append("## 子会话\n")
        for cid, ctitle, crel in child_links:
            out.append(f"- [{ctitle}]({crel}) (`{cid}`)")
        out.append("")
    return "\n".join(out)


def parse_chatgpt_conversation(
    conv: dict,
    source_label: str,
    redaction_log: list,
    topic_rules: list[tuple[str, list[str]]],
) -> dict:
    cid = conv.get("id") or conv.get("conversation_id") or sha256_bytes(json.dumps(conv, sort_keys=True).encode())[:16]
    title = conv.get("title") or "Untitled ChatGPT Conversation"
    created_at = ts_to_iso(conv.get("create_time"))
    updated_at = ts_to_iso(conv.get("update_time") or conv.get("create_time"))
    mapping = conv.get("mapping") or {}
    current_node = conv.get("current_node")

    def extract_msg(node_id: str, node: dict):
        msg = node.get("message")
        if not msg:
            return None
        role = (msg.get("author") or {}).get("role") or "unknown"
        content = msg.get("content") or {}
        ctype = content.get("content_type") or "text"
        parts = content.get("parts") or []
        texts = []
        for p in parts:
            if isinstance(p, str) and p.strip():
                texts.append(p)
            elif isinstance(p, dict) and p.get("text"):
                texts.append(p["text"])
        if content.get("text"):
            texts.append(content["text"])
        body = "\n\n".join(texts).strip()
        if not body:
            return None
        return {
            "node_id": node_id,
            "role": role,
            "ctype": ctype,
            "ts": ts_to_iso(msg.get("create_time")),
            "body": body,
        }

    main_ids = []
    cur = current_node
    visited = set()
    while cur and cur in mapping and cur not in visited:
        visited.add(cur)
        main_ids.append(cur)
        cur = mapping[cur].get("parent")
    main_ids.reverse()

    entries = []
    file_hits: collections.Counter = collections.Counter()
    for ordinal, nid in enumerate(main_ids, 1):
        m = extract_msg(nid, mapping[nid])
        if not m:
            continue
        cb, h = redact(m["body"])
        file_hits.update(h)
        if m["role"] in ("user", "assistant"):
            entries.append({
                "ordinal": ordinal, "ts": m["ts"], "kind": "message", "role": m["role"],
                "label": "User" if m["role"] == "user" else "Assistant",
                "body": cb, "collapsible": False,
            })
        else:
            t_body, _ = truncate(cb, TOOL_TRUNCATE_CHARS)
            entries.append({
                "ordinal": ordinal, "ts": m["ts"], "kind": "tool_output", "role": m["role"],
                "label": f"{m['role']} ({m['ctype']}, ordinal {ordinal})",
                "body": t_body, "collapsible": True,
            })

    clean_title, th = redact(title)
    file_hits.update(th)
    if file_hits:
        for rule, cnt in sorted(file_hits.items()):
            redaction_log.append((f"{source_label}#{cid}", rule, cnt))
    sample = "\n".join(e["body"][:400] for e in entries if e["kind"] == "message" and e["role"] == "user")
    return {
        "id": cid,
        "platform": "chatgpt",
        "kind": "conversation",
        "is_branch": False,
        "in_state_db": True,
        "title": clean_title,
        "created_at": created_at,
        "updated_at": updated_at,
        "cwd": "",
        "project": "ChatGPT",
        "topics": classify_topics(clean_title, "", sample, topic_rules),
        "archived": bool(conv.get("is_archived")),
        "parent_id": "",
        "model": conv.get("default_model_slug") or "",
        "source_path": f"{source_label}#{cid}",
        "source_sha256": sha256_bytes(json.dumps(conv, sort_keys=True, ensure_ascii=False).encode()),
        "entries": entries,
        "message_count": sum(1 for e in entries if e["kind"] == "message"),
        "tool_call_count": sum(1 for e in entries if e["kind"] == "tool_output"),
        "redaction_count": sum(file_hits.values()),
    }


def rebuild_index(kb_root: Path) -> dict:
    manifest = load_manifest(kb_root)
    all_rows = sorted(manifest.values(), key=lambda r: r.get("created_at") or "", reverse=True)

    idx_dir = kb_root / "08-index"
    idx_dir.mkdir(parents=True, exist_ok=True)
    csv_cols = [
        "id", "platform", "kind", "title", "created_at", "updated_at",
        "cwd", "project", "topics", "archived", "parent_id",
        "message_count", "tool_call_count", "source_path", "source_sha256", "md_path", "status",
    ]
    with (idx_dir / "sessions.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=csv_cols)
        w.writeheader()
        for r in all_rows:
            row = {c: r.get(c, "") for c in csv_cols}
            if isinstance(row["topics"], list):
                row["topics"] = "; ".join(row["topics"])
            w.writerow(row)

    db_path = idx_dir / "brain.sqlite"
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE sessions (
            id TEXT, platform TEXT, kind TEXT, title TEXT, created_at TEXT,
            updated_at TEXT, cwd TEXT, project TEXT, topics TEXT,
            archived INTEGER, parent_id TEXT, message_count INTEGER,
            tool_call_count INTEGER, source_path TEXT, source_sha256 TEXT,
            md_path TEXT PRIMARY KEY, status TEXT
        );
        CREATE VIRTUAL TABLE docs_fts USING fts5(
            doc_id, platform, title, project, topics, created_at, md_path, content,
            tokenize='unicode61'
        );
    """)

    fts_rows = 0
    for r in all_rows:
        topics_str = "; ".join(r["topics"]) if isinstance(r.get("topics"), list) else str(r.get("topics", ""))
        md_rel = r["md_path"]
        conn.execute(
            "INSERT OR REPLACE INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                r["id"], r["platform"], r.get("kind", ""), r["title"], r.get("created_at", ""),
                r.get("updated_at", ""), r.get("cwd", ""), r.get("project", ""), topics_str,
                1 if r.get("archived") else 0, r.get("parent_id", ""),
                int(r.get("message_count") or 0), int(r.get("tool_call_count") or 0),
                r.get("source_path", ""), r.get("source_sha256", ""), md_rel, r.get("status", ""),
            ),
        )
        mp = kb_root / md_rel
        body_text = mp.read_text(encoding="utf-8", errors="replace")[:120000] if mp.exists() else r["title"]
        conn.execute(
            "INSERT INTO docs_fts VALUES (?,?,?,?,?,?,?,?)",
            (
                r["id"], r["platform"], cjk_segment(r["title"]), r.get("project", ""),
                cjk_segment(topics_str), r.get("created_at", ""), md_rel,
                cjk_segment(r["title"] + "\n" + body_text),
            ),
        )
        fts_rows += 1
    conn.commit()
    conn.close()
    return {"sessions": len(all_rows), "fts_rows": fts_rows}


def import_codex(
    kb_root: Path,
    codex_home: Path,
    *,
    topics_config: Path | None = None,
    force: bool = False,
) -> dict:
    topic_rules, project_aliases = load_routing_rules(kb_root, topics_config)
    meta_map, index_titles = load_codex_metadata(codex_home)
    manifest = load_manifest(kb_root)
    redaction_log: list = []

    files: list[Path] = []
    for root_dir in (codex_home / "sessions", codex_home / "archived_sessions"):
        if root_dir.exists():
            files.extend(
                sorted(
                    p for p in root_dir.rglob("*.jsonl*")
                    if p.is_file() and (p.name.endswith(".jsonl") or p.name.endswith(".jsonl.zst"))
                )
            )

    stats = {"total_source": len(files), "converted": 0, "skipped_unchanged": 0, "failed": 0}
    seen_ids = set()
    parsed = []
    for f in files:
        sp = str(f)
        fsha = sha256_file(f)
        prev = manifest.get(sp)
        if not force and prev and prev.get("source_sha256") == fsha and (kb_root / prev["md_path"]).exists():
            stats["skipped_unchanged"] += 1
            seen_ids.add(prev.get("id", ""))
            continue
        try:
            rec = parse_codex_rollout(f, meta_map, index_titles, redaction_log, topic_rules, project_aliases)
            if rec["id"] in seen_ids:
                rec["disambig"] = rec["source_sha256"][:6]
            seen_ids.add(rec["id"])
            parsed.append(rec)
        except Exception:
            stats["failed"] += 1

    for rec in parsed:
        date_str = (rec["created_at"] or "unknown-date")[:10]
        ym = date_str[:7] if re.match(r"\d{4}-\d{2}", date_str) else "unknown"
        yyyy, mm = ym.split("-") if "-" in ym else ("unknown", "00")
        extra = f"_{rec['disambig']}" if rec.get("disambig") else ""
        fname = f"{date_str}_{slugify(rec['title'])}_{rec['id'][-8:]}{extra}.md"
        subdir = "03-codex/sessions/subagents" if rec["is_branch"] else "03-codex/sessions"
        rec["md_path"] = str(Path(subdir) / yyyy / mm / fname)

    parent_children = collections.defaultdict(list)
    for rec in parsed:
        if rec.get("parent_id"):
            parent_children[rec["parent_id"]].append((rec["id"], rec["title"], rec["md_path"]))

    for rec in parsed:
        out_path = kb_root / rec["md_path"]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        clinks = [
            (cid, ctitle, os.path.relpath(kb_root / cmd, out_path.parent))
            for cid, ctitle, cmd in parent_children.get(rec["id"], [])
        ]
        out_path.write_text(render_session_markdown(rec, clinks), encoding="utf-8")
        stats["converted"] += 1
        manifest[rec["source_path"]] = {
            "id": rec["id"], "platform": "codex", "kind": rec["kind"], "title": rec["title"],
            "created_at": rec["created_at"], "updated_at": rec["updated_at"], "cwd": rec["cwd"],
            "project": rec["project"], "topics": rec["topics"], "archived": rec["archived"],
            "parent_id": rec["parent_id"], "message_count": rec["message_count"],
            "tool_call_count": rec["tool_call_count"], "redaction_count": rec["redaction_count"],
            "source_path": rec["source_path"], "source_sha256": rec["source_sha256"],
            "md_path": rec["md_path"], "status": "converted",
        }

    save_manifest(kb_root, manifest)
    idx_stats = rebuild_index(kb_root)
    return {"codex": stats, "redactions": sum(r[2] for r in redaction_log), "index": idx_stats}


def import_chatgpt(
    kb_root: Path,
    input_dir: Path,
    *,
    topics_config: Path | None = None,
    force: bool = False,
) -> dict:
    topic_rules, _ = load_routing_rules(kb_root, topics_config)
    manifest = load_manifest(kb_root)
    redaction_log: list = []
    sources = (
        sorted(p for p in input_dir.rglob("*") if p.is_file() and (p.suffix.lower() == ".zip" or p.name == "conversations.json"))
        if input_dir.exists()
        else []
    )
    stats = {"total_source": 0, "converted": 0, "skipped_unchanged": 0, "failed": 0}
    for src in sources:
        if src.suffix.lower() == ".zip":
            with zipfile.ZipFile(src, "r") as zf:
                names = [n for n in zf.namelist() if n.endswith("conversations.json")]
                if not names:
                    continue
                convs = json.loads(zf.read(names[0]).decode("utf-8"))
        else:
            convs = json.loads(src.read_text(encoding="utf-8"))
        for conv in convs:
            stats["total_source"] += 1
            try:
                rec = parse_chatgpt_conversation(conv, str(src), redaction_log, topic_rules)
                prev = manifest.get(rec["source_path"])
                if not force and prev and prev.get("source_sha256") == rec["source_sha256"] and (kb_root / prev["md_path"]).exists():
                    stats["skipped_unchanged"] += 1
                    continue
                date_str = (rec["created_at"] or "unknown-date")[:10]
                yyyy, mm = (date_str[:4], date_str[5:7]) if re.match(r"\d{4}-\d{2}", date_str) else ("unknown", "00")
                fname = f"{date_str}_{slugify(rec['title'])}_{rec['id'][-8:]}.md"
                rel = Path("02-chatgpt/conversations") / yyyy / mm / fname
                out_path = kb_root / rel
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(render_session_markdown(rec), encoding="utf-8")
                manifest[rec["source_path"]] = {
                    "id": rec["id"], "platform": "chatgpt", "kind": "conversation",
                    "title": rec["title"], "created_at": rec["created_at"], "updated_at": rec["updated_at"],
                    "cwd": "", "project": "ChatGPT", "topics": rec["topics"], "archived": rec["archived"],
                    "parent_id": "", "message_count": rec["message_count"], "tool_call_count": rec["tool_call_count"],
                    "redaction_count": rec["redaction_count"], "source_path": rec["source_path"],
                    "source_sha256": rec["source_sha256"], "md_path": str(rel), "status": "converted",
                }
                stats["converted"] += 1
            except Exception:
                stats["failed"] += 1

    save_manifest(kb_root, manifest)
    idx_stats = rebuild_index(kb_root)
    return {"chatgpt": stats, "redactions": sum(r[2] for r in redaction_log), "index": idx_stats}


def search_brain(
    kb_root: Path,
    query: str = "",
    *,
    platform: str | None = None,
    project: str | None = None,
    topic: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 20,
) -> list[dict]:
    db_path = kb_root / "08-index" / "brain.sqlite"
    if not db_path.exists():
        raise FileNotFoundError("Index missing; run import-codex, import-chatgpt, or rebuild-index first.")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    where, params = [], []
    if query:
        where.append("docs_fts MATCH ?")
        params.append(fts_query_prepare(query))
    if platform:
        where.append("platform = ?")
        params.append(platform)
    if project:
        where.append("project LIKE ?")
        params.append(f"%{project}%")
    if topic:
        where.append("topics LIKE ?")
        params.append(f"%{cjk_segment(topic).strip()}%")
    if since:
        where.append("created_at >= ?")
        params.append(since)
    if until:
        where.append("created_at <= ?")
        params.append(until + " 23:59:59")

    sql = "SELECT doc_id, platform, title, project, topics, created_at, md_path"
    sql += ", snippet(docs_fts, 7, '【', '】', '…', 24) AS snip FROM docs_fts" if query else ", '' AS snip FROM docs_fts"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += (" ORDER BY bm25(docs_fts)" if query else " ORDER BY created_at DESC") + " LIMIT ?"
    params.append(limit)
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    for r in rows:
        r["title"] = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", r["title"]).strip()
        r["snippet"] = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", r.pop("snip") or "").replace("\n", " ").strip()
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Obsidian AI Brain CLI (Codex & ChatGPT archiver + FTS5)")
    ap.add_argument("--root", default=os.environ.get("OBSIDIAN_BRAIN_ROOT", "./brain-data"), help="Archive root")
    ap.add_argument("--topics-config", type=Path, default=None, help="JSON config defining topic_rules & project_aliases")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("import-codex")
    p1.add_argument("--codex-home", default=os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex")))
    p1.add_argument("--force", action="store_true")

    p2 = sub.add_parser("import-chatgpt")
    p2.add_argument("--input", default="00-inbox/chatgpt-export")
    p2.add_argument("--force", action="store_true")

    sub.add_parser("rebuild-index")

    p4 = sub.add_parser("search")
    p4.add_argument("query", nargs="?", default="")
    p4.add_argument("--since")
    p4.add_argument("--until")
    p4.add_argument("--project")
    p4.add_argument("--topic")
    p4.add_argument("--platform")
    p4.add_argument("--limit", type=int, default=20)

    args = ap.parse_args(argv)
    kb_root = Path(args.root).expanduser().resolve()

    if args.cmd == "import-codex":
        print(json.dumps(import_codex(kb_root, Path(args.codex_home).expanduser(), topics_config=args.topics_config, force=args.force), ensure_ascii=False, indent=2))
    elif args.cmd == "import-chatgpt":
        print(json.dumps(import_chatgpt(kb_root, kb_root / args.input, topics_config=args.topics_config, force=args.force), ensure_ascii=False, indent=2))
    elif args.cmd == "rebuild-index":
        print(json.dumps(rebuild_index(kb_root), ensure_ascii=False, indent=2))
    elif args.cmd == "search":
        hits = search_brain(kb_root, args.query, platform=args.platform, project=args.project, topic=args.topic, since=args.since, until=args.until, limit=args.limit)
        print(json.dumps(hits, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
