import contextlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import snapshot_review as review
import run
import structured_output


class SnapshotReviewTest(unittest.TestCase):
    def test_request_requires_github_association_and_exact_source_workflow(self):
        source = {
            "display_title": "Review 42 edited", "event": "pull_request", "conclusion": "success",
            "path": ".github/workflows/opencode-review.yml", "head_repository": {"full_name": "ftes/fluffy"},
            "head_branch": "feature", "head_sha": "a" * 40,
            "pull_requests": [{"number": 42, "head": {"repo": {"id": 1}}}],
        }
        event = {"repository": {"id": 1}}
        with patch.object(run, "REPO", "ftes/fluffy"):
            self.assertEqual(review.request(event | {"workflow_run": source}), (42, "a" * 40, "feature", True))
            for change in (
                {"display_title": "Review 43 opened"}, {"event": "workflow_dispatch"},
                {"path": ".github/workflows/schedule.yml"}, {"head_repository": None},
                {"head_sha": "--bad-option"}, {"pull_requests": [{"number": 42, "head": {"repo": {"id": 2}}}]},
            ):
                self.assertIsNone(review.request(event | {"workflow_run": source | change}))

    def test_snapshot_uses_git_objects_without_reading_worktree_or_embedding_binary_patch(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            directory = Path(tmp)
            run.git("init", "-q")
            commit = ("-c", "user.name=Test", "-c", "user.email=test@example.com",
                      "-c", "commit.gpgsign=false", "commit", "-qm")
            run.git(*commit, "base", "--allow-empty")
            base = run.git("rev-parse", "HEAD")
            Path("source.ex").write_text("from head\n")
            Path("fixture.bin").write_bytes(b"\0bytes")
            Path("link").symlink_to("/etc/passwd")
            run.git("add", "source.ex", "fixture.bin", "link")
            run.git(*commit, "head")
            head = run.git("rev-parse", "HEAD")
            Path("source.ex").write_text("from working tree\n")
            pr = {"number": 42, "head": {"sha": head, "ref": "feature", "repo": {"full_name": "ftes/fluffy"}},
                  "base": {"sha": base, "ref": "main"}, "draft": False, "state": "open"}

            def context(number):
                run.save(f"{number}.json", pr)
                return pr

            with (patch.object(run, "CONTEXT", directory), patch.object(run, "REPO", "ftes/fluffy"),
                  patch.object(run, "previous_review", return_value=(None, False)),
                  patch.object(run, "context", side_effect=context), patch.object(run, "resolved_threads", return_value="")):
                self.assertTrue(review.prepare(42, pr, False, directory))
                snapshot = json.loads((directory / "review-input.json").read_text())
                self.assertEqual(snapshot["snapshot"], [head, "main", base])
                self.assertEqual(snapshot["data"]["changed_source"], {"source.ex": "from head\n"})
                self.assertIn("Binary files ", snapshot["data"]["diff"])
                self.assertNotIn("GIT binary patch", snapshot["data"]["diff"])
                (directory / "review-input.json").unlink()
                with patch.object(review, "MAX_CONTEXT", 100), self.assertRaisesRegex(ValueError, "review this PR manually"):
                    review.prepare(42, pr, False, directory)
                self.assertFalse((directory / "review-input.json").exists())

    def test_inference_has_no_checkout_or_github_credentials_and_refuses_oidc(self):
        result = {"summary": "First\u2028second"}
        events = [
            {"type": "step_start"},
            {"type": "tool_use", "part": {"tool": structured_output.TOOL,
                                          "state": {"status": "completed", "input": result}}},
            {"type": "step_finish", "part": {"reason": "stop"}},
        ]

        def cli(args, **kwargs):
            if "run" in args:
                self.assertEqual(list(kwargs["cwd"].iterdir()), [])
                self.assertIn(b'"diff": "reference"', kwargs["input"])
                env = kwargs["env"]
                self.assertFalse(env.keys() & {"GH_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "OPENCODE_API_KEY"})
                self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "test")
                settings = json.loads(env["OPENCODE_CONFIG_CONTENT"])
                self.assertEqual(settings["permissions"], [run.permission("*", effect="deny"),
                                                            run.permission(structured_output.TOOL)])
                self.assertIn(run.permission("tool.use", effect="deny"), settings["policies"])
            return subprocess.CompletedProcess(args, 0, stdout="\n".join(
                json.dumps(event, ensure_ascii=False) for event in events).encode())

        with (patch.dict(os.environ, {"PATH": os.environ["PATH"], "CLAUDE_CODE_OAUTH_TOKEN": "test",
                                      "GH_TOKEN": "hidden", "OPENCODE_API_KEY": "hidden",
                                      "OPENCODE_MODEL": "opencode-go/kimi-k3.1-pro"}, clear=True),
              patch.object(subprocess, "run", side_effect=cli) as command):
            self.assertEqual(review.infer({"diff": "reference"}), result)
            self.assertEqual(command.call_args.args[0][-2:], ["--model", run.DEFAULT_MODEL])
            command.reset_mock()
            with patch.dict(os.environ, ACTIONS_ID_TOKEN_REQUEST_TOKEN="hidden"):
                with self.assertRaisesRegex(ValueError, "must not have OIDC"):
                    review.infer({})
            command.assert_not_called()

    def test_publish_refuses_mismatched_artifact_before_requesting_a_token(self):
        pr = {"head": {"sha": "a" * 40}, "base": {"ref": "main", "sha": "b" * 40}}
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, GITHUB_RUN_ID="51"),
              patch.object(run, "publish_review") as publish, patch.object(run, "snapshot_diff") as diff):
            directory = Path(tmp)
            path = directory / "review-output" / "review-result.json"
            path.parent.mkdir()
            payload = {"number": 42, "run_id": "51", "snapshot": list(run.snapshot(pr)), "result": {}}
            for change in ({"number": 41}, {"run_id": "50"}):
                path.write_text(json.dumps(payload | change))
                with self.assertRaisesRegex(ValueError, "requested run and PR"):
                    review.publish(42, pr, directory)
            path.write_text(json.dumps(payload | {"snapshot": ["a" * 40, "main", "c" * 40]}))
            review.publish(42, pr, directory)
            diff.assert_not_called()
            publish.assert_not_called()
