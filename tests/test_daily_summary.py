"""Unit tests for daily_summary.py."""
from __future__ import annotations

import copy
from pathlib import Path
import tempfile
import unittest

from obsidian_ai_brain.daily_summary import DEFAULT_HEADING, apply_batch, local_date, render_summary


class DailySummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.vault = self.root / "vault"
        self.runtime = self.root / "runtime"
        (self.vault / "Templates").mkdir(parents=True)
        (self.vault / "Templates/每日笔记模板.md").write_text("# {{date}}\n\n- [ ] 原有任务\n", encoding="utf-8")
        self.batch = {
            "scan_end": "2026-10-15T23:00:00+08:00",
            "entries": [{
                "date": "2026-10-15",
                "keys": ["codex:a:t1"],
                "timestamps": ["2026-10-15T14:59:59Z"],
                "body": "### 测试\n\n- 聊天概要。",
            }],
        }

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_batch(self, batch=None):
        return apply_batch(batch or self.batch, vault=self.vault, runtime=self.runtime)

    def test_replay_and_preserve_existing(self):
        path = self.vault / "Daily notes/2026-10-15.md"
        path.parent.mkdir()
        original = "# 今天\n\n- [x] 用户已完成\n- [ ] 用户未完成\n"
        path.write_text(original, encoding="utf-8")
        self.run_batch()
        first = path.read_bytes()
        self.assertTrue(first.startswith(original.encode("utf-8")))
        self.assertEqual(self.run_batch()["written"], [])
        self.assertEqual(path.read_bytes(), first)
        self.assertEqual(path.read_text(encoding="utf-8").count(DEFAULT_HEADING), 1)

    def test_late_and_midnight_routing(self):
        self.assertEqual(local_date("2026-10-15T15:30:00Z"), "2026-10-15")
        self.assertEqual(local_date("2026-10-15T16:00:00Z"), "2026-10-16")
        late = copy.deepcopy(self.batch)
        late["entries"][0]["timestamps"] = ["2026-10-15T15:30:00Z"]
        self.run_batch(late)
        next_day = copy.deepcopy(self.batch)
        next_day["entries"][0].update(
            date="2026-10-16",
            keys=["chatgpt:b:t2"],
            timestamps=["2026-10-15T16:00:00Z"],
        )
        self.run_batch(next_day)
        self.assertTrue((self.vault / "Daily notes/2026-10-16.md").exists())

    def test_bad_date_does_not_advance_progress(self):
        bad = copy.deepcopy(self.batch)
        bad["entries"][0]["timestamps"] = ["2026-10-15T16:00:00Z"]
        with self.assertRaises(ValueError):
            self.run_batch(bad)
        self.assertFalse((self.runtime / "state.json").exists())

    def test_pending_and_crash_replay(self):
        self.batch["pending"] = [{"thread_id": "b", "reason": "正文读取失败"}]
        self.run_batch()
        path = self.vault / "Daily notes/2026-10-15.md"
        first = path.read_bytes()
        (self.runtime / "state.json").unlink()
        result = self.run_batch()
        self.assertEqual(path.read_bytes(), first)
        self.assertEqual(result["pending"][0]["reason"], "正文读取失败")

    def test_stale_batch_cannot_reset_checkpoint(self):
        self.run_batch()
        before = (self.runtime / "state.json").read_bytes()
        stale = copy.deepcopy(self.batch)
        stale["scan_end"] = "2026-10-15T22:00:00+08:00"
        with self.assertRaises(ValueError):
            self.run_batch(stale)
        self.assertEqual((self.runtime / "state.json").read_bytes(), before)

    def test_new_summary_is_folded_and_sources_preserved(self):
        body = "### 来源与边界\n\n- 来源：[原链接](https://example.com)\n- 附件未核验。"
        rendered = render_summary(body)
        self.assertTrue(rendered.startswith("> [!info]- 来源与边界\n"))
        recovered = "\n".join(line[2:] for line in rendered.splitlines()[1:])
        self.assertEqual(recovered, body)
        self.assertEqual(render_summary(rendered), rendered)

    def test_new_summary_stays_before_later_section(self):
        path = self.vault / "Daily notes/2026-10-15.md"
        path.parent.mkdir()
        original = "# 今天\n\n" + DEFAULT_HEADING + "\n\n### 旧摘要\n- 旧正文。\n\n## 用户复盘\n原有个人答案。\n"
        path.write_text(original, encoding="utf-8")
        self.run_batch()
        text = path.read_text(encoding="utf-8")
        self.assertIn("### 旧摘要\n- 旧正文。", text)
        self.assertIn("## 用户复盘\n原有个人答案。", text)
        self.assertLess(text.index("> [!info]- 测试"), text.index("## 用户复盘"))
        self.assertIn("<!-- chat-summary:", text)


if __name__ == "__main__":
    unittest.main()
