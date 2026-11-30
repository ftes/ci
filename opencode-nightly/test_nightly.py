import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import nightly
import run


class NightlyTest(unittest.TestCase):
    def test_stage_reconstructs_the_exact_tree_using_only_tracked_regular_files(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            run.git("init", "-q")
            Path("lib").mkdir()
            Path("lib/sample.ex").write_text("old\n")
            Path("lib/link.ex").symlink_to("sample.ex")
            run.git("add", ".")
            run.git("-c", "user.name=Test", "-c", "user.email=test@example.test",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "base")
            parent = run.git("rev-parse", "HEAD")
            files = {"lib/sample.ex": "new\n"}
            tree = nightly.stage(parent, files)
            self.assertEqual(run.git("show", f"{tree}:lib/sample.ex"), "new")
            self.assertEqual(Path("lib/sample.ex").read_text(), "old\n")
            self.assertEqual(nightly.stage(parent, files), tree)
            for path in ("lib/link.ex", "lib/new.ex"):
                with self.assertRaisesRegex(ValueError, "existing regular tracked"):
                    nightly.stage(parent, {path: "new\n"})
            with self.assertRaisesRegex(ValueError, "changed lines"):
                nightly.stage(parent, {"lib/sample.ex": "new\n" * nightly.MAX_LINES})

    def test_rejects_excluded_paths_and_reserves_editing_for_the_primary(self):
        with patch.dict(os.environ, NIGHTLY_EXCLUDE="lib/generated/*.ex"):
            with self.assertRaisesRegex(ValueError, "proposal path"):
                nightly.valid_files({"lib/generated/protocol.ex": "content"})
            config = nightly.settings()
        self.assertNotIn("permissions", config["agents"]["survey"])
        self.assertIn(run.permission("edit", "lib/generated/*.ex", "deny"), config["agents"]["ci"]["permissions"])
        self.assertEqual({rule["action"] for rule in config["permissions"] if rule["effect"] == "allow"},
                         {"read", "glob", "grep"})

    def test_logs_tool_metadata_only_and_returns_plain_final_text(self):
        events = [
            {"type": "step_start"},
            {"type": "tool_use", "part": {"tool": "subagent", "state": {"status": "completed", "output": "private"}}},
            {"type": "tool_use"},
            {"type": "step_finish", "part": {"reason": "tool-calls"}},
            {"type": "step_start"},
            {"type": "text", "part": {"text": "No suitable edit."}},
            {"type": "step_finish", "part": {"reason": "stop"}},
        ]
        with contextlib.redirect_stdout(io.StringIO()) as logs:
            self.assertEqual(nightly.result_from_events("\n".join(map(json.dumps, events)).encode()),
                             "No suitable edit.")
        self.assertIn('"subagent:completed": 1', logs.getvalue())
        self.assertIn('"other:unknown": 1', logs.getvalue())
        self.assertNotIn("private", logs.getvalue())
