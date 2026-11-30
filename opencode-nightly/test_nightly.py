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
from describe import FIELDS, summary_from_events


class NightlyTest(unittest.TestCase):
    def test_only_structured_tool_output_becomes_pr_prose(self):
        answer = dict(zip(FIELDS, ("Extract the form helper.", "Remove repeated setup.", "Keep assertions local.")))
        call = {"tool": "llm", "status": "completed", "input": {"schema": True}}
        state = {"status": "completed", "metadata": {"metadata": {"toolCalls": [call]}}}
        event = {"type": "tool_use", "part": {"tool": "execute", "state": state}}
        state["output"] = json.dumps(answer)
        self.assertEqual(summary_from_events(json.dumps(event), "secret"), " ".join(answer.values()))
        for unsafe in ("Fixes #123", "leak secret", "foo\nother-output=1", "<!--hidden-->"):
            state["output"] = json.dumps(answer | {"why": unsafe})
            self.assertEqual(summary_from_events(json.dumps(event), "secret"), "")
        self.assertEqual(summary_from_events(json.dumps({"type": "text", "part": answer}), "secret"), "")

    def test_opens_the_checked_pr_ready_for_review(self):
        repo = "ftes/example"
        branch = "opencode/nightly-123"
        identity = {"base": "parent", "run": "123"}
        pr = {"head": {"repo": {"full_name": repo}, "ref": branch, "sha": "commit"},
              "base": {"sha": "parent", "ref": "main"}, "user": {"login": run.BOT},
              "state": "open", "draft": False, "html_url": "https://example.test/pull/1"}
        with (patch.object(run, "REPO", repo), patch.object(run, "api", side_effect=[[], pr]) as api,
              patch.object(nightly, "actor_allowed"),
              patch.object(nightly, "open_prs", return_value=[]),
              patch.object(nightly, "remote_head", side_effect=[None, "parent", "parent", "parent", "commit"]),
              patch.object(nightly, "stage", return_value="tree"),
              patch.object(run, "app_token", return_value=contextlib.nullcontext("app-token")),
              patch.object(run, "git", return_value="commit"), patch.object(run, "git_http_env"),
              contextlib.redirect_stdout(io.StringIO())):
            nightly.publish("main", identity, {"lib/sample.ex": "new\n"}, "tree",
                            "Share the conversion path to keep cookie fields consistent.")
        self.assertIs(api.call_args.kwargs["payload"]["draft"], False)
        self.assertEqual(api.call_args.kwargs["payload"]["body"],
                         "## Summary\n\nShare the conversion path to keep cookie fields consistent.\n\n"
                         "## Verification\n\n`mix check` passed.")

    def test_artifact_keeps_valid_summary_and_accepts_older_proposals(self):
        identity = {"base": "parent", "run": "123"}
        files = {"lib/sample.ex": "new\n"}
        summary = "Replace `x < 0` with an early return."
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ, NIGHTLY_EDIT_PATHS="lib/*.ex", NIGHTLY_EXCLUDE="")):
            path = Path(tmp) / "proposal.json"
            nightly.write_proposal(path, identity, files, summary)
            self.assertEqual(nightly.read_proposal(path, identity), (files, summary))
            path.write_text(json.dumps(identity | {"files": files}))
            self.assertEqual(nightly.read_proposal(path, identity), (files, ""))
            for unsafe in ("Fixes #1", "<details>Hidden</details>", "<!-- hidden -->"):
                with self.subTest(unsafe=unsafe):
                    nightly.write_proposal(path, identity, files, unsafe)
                    self.assertEqual(nightly.read_proposal(path, identity), (files, ""))

    def test_normalization_drops_the_summary_when_an_edit_disappears(self):
        identity = {"base": "parent", "run": "123"}
        files = {"lib/changes.ex": "changed", "lib/formatting.ex": "unformatted"}
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ, NIGHTLY_EDIT_PATHS="lib/*.ex", NIGHTLY_EXCLUDE=""),
              patch.object(nightly, "original", return_value=b"original"),
              patch.object(run, "capture", side_effect=[b"changed", b"original"]),
              patch.object(nightly, "stage", return_value="tree"),
              patch.object(nightly, "output")):
            directory = Path(tmp)
            (directory / "proposal").mkdir()
            nightly.write_proposal(directory / "proposal" / "proposal.json", identity, files, "Describe both edits.")
            nightly.normalize(identity, directory)
            self.assertEqual(nightly.read_proposal(directory / "normalized" / "proposal.json", identity),
                             ({"lib/changes.ex": "changed"}, ""))

    def test_retry_requires_the_existing_pr_to_match_the_checked_base_and_tree(self):
        repo = "ftes/example"
        parent, tree = "parent", "tree"
        commit = {"parents": [{"sha": parent}], "tree": {"sha": tree}}
        pr = {"head": {"repo": {"full_name": repo}, "ref": "opencode/nightly-123", "sha": "a" * 40},
              "base": {"sha": parent, "ref": "main"}, "user": {"login": run.BOT},
              "draft": False, "html_url": "https://example.test/pull/1"}
        with (patch.object(run, "REPO", repo), patch.object(run, "api") as api,
              patch.object(nightly, "actor_allowed"), patch.object(nightly, "stage", return_value=tree),
              patch.object(run, "app_token") as auth, contextlib.redirect_stdout(io.StringIO())):
            args = ("main", {"base": parent, "run": "123"}, {"lib/sample.ex": "new\n"}, tree)
            api.side_effect = [[pr], commit]
            nightly.publish(*args)
            api.side_effect = [[pr | {"base": {"sha": "moved", "ref": "main"}}]]
            with self.assertRaisesRegex(ValueError, "differs from the checked parent"):
                nightly.publish(*args)
            api.side_effect = [[pr], commit | {"tree": {"sha": "different"}}]
            with self.assertRaisesRegex(ValueError, "does not contain the checked commit"):
                nightly.publish(*args)
            auth.assert_not_called()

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
        with patch.dict(os.environ, NIGHTLY_EDIT_PATHS="lib/runtime/*.ex lib/generated/*.ex",
                        NIGHTLY_EXCLUDE="lib/generated/*.ex"):
            with self.assertRaisesRegex(ValueError, "proposal path"):
                nightly.valid_files({"lib/generated/protocol.ex": "content"})
            with self.assertRaisesRegex(ValueError, "proposal path"):
                nightly.valid_files({"lib/client/browser.ex": "content"})
            self.assertTrue(nightly.editable("lib/runtime/session.ex"))
            config = nightly.settings()
        self.assertNotIn("permissions", config["agents"]["survey"])
        self.assertIn(run.permission("edit", "lib/generated/*.ex", "deny"), config["agents"]["ci"]["permissions"])
        self.assertEqual({rule["action"] for rule in config["permissions"] if rule["effect"] == "allow"},
                         {"read", "glob", "grep"})

    def test_nested_mix_task_filenames_are_eligible_without_allowing_traversal(self):
        with patch.dict(os.environ, NIGHTLY_EDIT_PATHS="lib/mix/*.ex test/mix/*.exs", NIGHTLY_EXCLUDE=""):
            self.assertTrue(nightly.editable("lib/mix/tasks/playwright.cli.ex"))
            self.assertTrue(nightly.editable("test/mix/tasks/playwright.install_test.exs"))
            self.assertFalse(nightly.editable("lib/mix/../outside.ex"))
            self.assertFalse(nightly.editable("lib/mix/tasks/.hidden.ex"))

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
