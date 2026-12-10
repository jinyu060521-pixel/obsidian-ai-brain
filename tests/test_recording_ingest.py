"""Unit tests for recording_ingest.py."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
import unittest

from obsidian_ai_brain import recording_ingest as mod


class RecordingIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.vault = root / "vault"
        self.runtime = root / "runtime"
        (self.vault / "课程笔记").mkdir(parents=True)
        (self.vault / "课程笔记/物理实验.md").write_text("原有笔记\n", encoding="utf-8")
        self.source = root / "export_test.md"
        self.source.write_text("# 基础物理实验课程导学\n\n### 发言人1 00:01\n实验课动手操作。\n", encoding="utf-8")
        self.summary = root / "summary.md"
        self.summary.write_text("### 要点\n\n- 实验课需要动手操作，读教材不能取代实践；细节仍须核对原文。\n", encoding="utf-8")

    def args(self, title=None):
        return argparse.Namespace(
            vault=self.vault,
            runtime=self.runtime,
            courses_config=None,
            tz="Asia/Shanghai",
            source=str(self.source),
            summary_file=str(self.summary),
            title=title,
            record_id="rec_demo_1234",
            recorded=None,
            source_url=None,
            course=None,
            summary_origin="AI 根据原文总结",
            dry_run=False,
        )

    def test_known_course_and_duplicate(self):
        args = self.args()
        res = mod.ingest(args)
        self.assertEqual(res["status"], "written")
        note = self.vault / "课程笔记/物理实验.md"
        original = note.read_bytes()
        self.assertIn("原有笔记", original.decode("utf-8"))
        self.assertIn("rec_demo_1234", original.decode("utf-8"))
        self.assertEqual(len(list((self.vault / "Raw sources/录音纪要归档").iterdir())), 1)

        dup = mod.ingest(args)
        self.assertEqual(dup["status"], "duplicate")
        self.assertEqual(note.read_bytes(), original)

    def test_unknown_course_goes_to_pending(self):
        mod.ingest(self.args("未识别课程研讨"))
        pending = self.vault / "课程笔记/课程笔记.md"
        self.assertIn("未识别课程研讨", pending.read_text(encoding="utf-8"))

    def test_recovers_state_after_interruption(self):
        args = self.args()
        mod.ingest(args)
        note = self.vault / "课程笔记/物理实验.md"
        before = note.read_bytes()
        (self.runtime / "state.json").unlink()
        replay = mod.ingest(args)
        self.assertEqual(replay["status"], "already-in-note")
        self.assertEqual(note.read_bytes(), before)
        self.assertIn("rec_demo_1234", json.loads((self.runtime / "state.json").read_text(encoding="utf-8"))["records"])


if __name__ == "__main__":
    unittest.main()
