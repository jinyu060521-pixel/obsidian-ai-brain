"""Unit tests for redact.py and chat_brain.py."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from obsidian_ai_brain import chat_brain
from obsidian_ai_brain.redact import redact


class RedactAndBrainTests(unittest.TestCase):
    def test_redactor_catches_credentials_and_pii(self):
        fake_openai = "sk-proj-" + "abcdefghijklmnopqrstuvwxyz123456"
        fake_github = "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789"
        cases = [
            (f"openai {fake_openai}", "openai_key"),
            ("Authorization: Bearer " + "abcdefghijklmnopqrstuvwxyz0123", "bearer"),
            (fake_github, "github_token"),
            ("id 11010519491231002X phone 13812345678", "cn_id_number"),
            ("https://alice:s3cr3tpass@example.com/repo", "url_credentials"),
        ]
        for raw, expected_rule in cases:
            cleaned, hits = redact(raw)
            self.assertIn(expected_rule, hits, f"Expected {expected_rule} for {raw!r}")
            self.assertNotIn("s3cr3tpass", cleaned)
            self.assertNotIn("13812345678", cleaned)
            self.assertNotIn("11010519491231002X", cleaned)

    def test_import_codex_chatgpt_and_fts_search(self):
        fake_openai = "sk-proj-" + "abcdefghijklmnopqrstuvwxyz123456"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codex_home = root / "codex_home"
            sess_dir = codex_home / "sessions" / "2026" / "10" / "15"
            sess_dir.mkdir(parents=True)
            rollout = sess_dir / "rollout-2026-10-15T10-00-00-11111111-2222-3333-4444-555555555555.jsonl"
            records = [
                {"ordinal": 0, "timestamp": "2026-10-15T02:00:00Z", "type": "session_meta",
                 "payload": {"id": "11111111-2222-3333-4444-555555555555", "cwd": "/work/obsidian-ai-brain"}},
                {"ordinal": 1, "timestamp": "2026-10-15T02:01:00Z", "type": "response_item",
                 "payload": {"type": "message", "role": "user",
                             "content": [{"type": "input_text", "text": f"如何推导高斯定理与通量公式？token {fake_openai}"}]}},
                {"ordinal": 2, "timestamp": "2026-10-15T02:02:00Z", "type": "response_item",
                 "payload": {"type": "message", "role": "assistant",
                             "content": [{"type": "output_text", "text": "通量积分通过闭合曲面包围电荷总量求解。"}]}},
            ]
            rollout.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")

            kb_root = root / "kb"
            res = chat_brain.import_codex(kb_root, codex_home)
            self.assertEqual(res["codex"]["converted"], 1)
            self.assertGreaterEqual(res["redactions"], 1)
            md_files = list((kb_root / "03-codex").rglob("*.md"))
            self.assertEqual(len(md_files), 1)
            content = md_files[0].read_text(encoding="utf-8")
            self.assertNotIn(fake_openai, content)
            self.assertIn("[REDACTED:api_key]", content)

            # Re-run should incrementally skip unchanged file
            res2 = chat_brain.import_codex(kb_root, codex_home)
            self.assertEqual(res2["codex"]["skipped_unchanged"], 1)

            # Import ChatGPT export JSON
            export_dir = kb_root / "00-inbox" / "chatgpt-export"
            export_dir.mkdir(parents=True)
            convs = [{
                "id": "conv-demo-001",
                "title": "Electromagnetism Notes",
                "create_time": 1760500000,
                "current_node": "n2",
                "mapping": {
                    "n1": {"id": "n1", "parent": None, "message": {"author": {"role": "user"}, "content": {"parts": ["Explain Faraday induction law."]}}},
                    "n2": {"id": "n2", "parent": "n1", "message": {"author": {"role": "assistant"}, "content": {"parts": ["EMF opposes change in magnetic flux."]}}},
                },
            }]
            (export_dir / "conversations.json").write_text(json.dumps(convs), encoding="utf-8")
            gpt_res = chat_brain.import_chatgpt(kb_root, export_dir)
            self.assertEqual(gpt_res["chatgpt"]["converted"], 1)

            # FTS5 CJK and English queries
            zh_hits = chat_brain.search_brain(kb_root, "高斯定理")
            self.assertEqual(len(zh_hits), 1)
            self.assertEqual(zh_hits[0]["platform"], "codex")
            en_hits = chat_brain.search_brain(kb_root, "Faraday", platform="chatgpt")
            self.assertEqual(len(en_hits), 1)


if __name__ == "__main__":
    unittest.main()
