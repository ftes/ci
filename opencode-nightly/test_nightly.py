import contextlib
import io
import json
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import nightly
import run


class NightlyTest(unittest.TestCase):
    def test_only_a_nonempty_failed_check_exports_a_bounded_single_line_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            mix = Path(tmp, "mix")
            mix.write_text("#!/bin/sh\nprintf '%09000d\\n' 0\nprintf 'compiler error\\nfake=output\\n' >&2\nexit 1\n")
            mix.chmod(0o755)
            outputs = Path(tmp, "outputs")
            with (patch.dict(os.environ, PATH=tmp, GITHUB_OUTPUT=str(outputs)),
                  contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO()))):
                with self.assertRaises(subprocess.CalledProcessError):
                    nightly.check_with_diagnostic()
                lines = outputs.read_text().splitlines()
                self.assertEqual(len(lines), 1)
                diagnostic = json.loads(lines[0].removeprefix("diagnostic="))
                self.assertLessEqual(len(diagnostic), nightly.DIAGNOSTIC_BYTES)
                self.assertTrue(diagnostic.endswith("compiler error\nfake=output"))
                outputs.unlink()
                mix.write_text("#!/bin/sh\nexit 0\n")
                nightly.check_with_diagnostic()
                self.assertFalse(outputs.exists())

    def test_repair_seeds_only_the_matching_sealed_proposal_in_the_editor_workspace(self):
        identity = {"repository": "ftes/example", "base": "base", "run": "123"}
        files = {"lib/a.ex": "failed edit"}
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ, NIGHTLY_EDIT_PATHS="lib/*.ex", NIGHTLY_EXCLUDE="")):
            directory = Path(tmp)
            workspace = directory / "workspace"
            (workspace / "lib").mkdir(parents=True)
            (directory / "failed").mkdir()
            nightly.write_proposal(directory / "failed/proposal.json", identity, files, "")
            originals = {"lib/a.ex": b"original"}
            with self.assertRaisesRegex(ValueError, "another run"):
                nightly.seed_repair(identity | {"run": "124"}, directory, workspace, originals)
            with self.assertRaisesRegex(ValueError, "outside the editor workspace"):
                nightly.seed_repair(identity, directory, workspace, {})
            self.assertEqual(nightly.seed_repair(identity, directory, workspace, originals), files)
            self.assertEqual(nightly.collect_edits(workspace, originals), files)

    def test_only_local_open_nightlies_or_legacy_drafts_block_selection(self):
        def pr(branch, repo="ftes/example", draft=False):
            return {"head": {"ref": branch, "repo": {"full_name": repo}}, "draft": draft}
        with patch.object(run, "REPO", "ftes/example"), patch.object(run, "api", return_value=[
            pr("opencode/nightly-1", repo="other/example"), pr("claude/nightly-2"),
        ]) as api:
            self.assertFalse(nightly.outstanding(nightly.open_prs()))
            for candidate in (pr("opencode/nightly-3"), pr("claude/nightly-4", draft=True)):
                api.return_value = [candidate]
                self.assertTrue(nightly.outstanding(nightly.open_prs()))

    def test_changed_bytes_in_same_file_invalidate_summary(self):
        identity = {"base": "parent"}
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ, NIGHTLY_EDIT_PATHS="lib/*.ex", NIGHTLY_EXCLUDE=""),
              patch.object(nightly, "original", return_value=b"old"),
              patch.object(run, "capture", return_value=b"formatted"),
              patch.object(nightly, "stage", return_value="tree"), patch.object(nightly, "output")):
            directory = Path(tmp)
            (directory / "proposal").mkdir()
            nightly.write_proposal(directory / "proposal/proposal.json", identity, {"lib/a.ex": "raw"}, "Old note")
            nightly.normalize(identity, directory)
            self.assertEqual(nightly.read_proposal(directory / "normalized/proposal.json", identity),
                             ({"lib/a.ex": "formatted"}, ""))

    def test_verify_checks_the_formatted_tree_and_detects_check_time_edits(self):
        source = Path("lib/sample.ex")
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            run.git("init", "-q")
            source.parent.mkdir()
            source.write_text("before\n")
            run.git("add", ".")
            run.git("-c", "user.name=Test", "-c", "user.email=test@example.test",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "base")
            parent = run.git("rev-parse", "HEAD")
            files = {str(source): "formatted\n"}
            tree = nightly.stage(parent, files)
            real_run = subprocess.run
            def invoke(args, **kwargs):
                if args == ["mix", "check"]:
                    self.assertEqual(source.read_text(), "formatted\n")
                    if change_during_check:
                        source.write_text("changed by checks\n")
                    return subprocess.CompletedProcess(args, 0)
                return real_run(args, **kwargs)
            with patch.object(subprocess, "run", side_effect=invoke):
                change_during_check = False
                with self.assertRaisesRegex(ValueError, "sealed tree"):
                    nightly.verify(parent, {str(source): "different\n"}, tree)
                nightly.verify(parent, files, tree)
                change_during_check = True
                with self.assertRaises(subprocess.CalledProcessError):
                    nightly.verify(parent, files, tree)

    def test_stricter_role_checks_manual_runs_and_scheduled_reruns(self):
        with (patch.dict(os.environ, NIGHTLY_MIN_ROLE="maintain", GITHUB_EVENT_NAME="schedule",
                         GITHUB_RUN_ATTEMPT="1", TRIGGERING_ACTOR="rerunner"),
              patch.object(run, "api", return_value={"permission": "write", "role_name": "write"}) as api):
            nightly.actor_allowed()
            api.assert_not_called()
            for event in ("schedule", "workflow_dispatch"):
                with patch.dict(os.environ, GITHUB_EVENT_NAME=event, GITHUB_RUN_ATTEMPT="2"):
                    with self.assertRaisesRegex(ValueError, "maintain or admin"):
                        nightly.actor_allowed()
                    api.assert_called_with("collaborators/rerunner/permission")
            api.return_value["role_name"] = "maintain"
            with patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch"):
                nightly.actor_allowed()

    def test_size_overrides_only_tighten_limits_and_count_utf8_bytes(self):
        with patch.dict(os.environ, NIGHTLY_MAX_FILE_BYTES="3"):
            self.assertEqual(nightly.byte_limit("NIGHTLY_MAX_FILE_BYTES", 10), 3)
            with self.assertRaises(ValueError):
                nightly.byte_limit("NIGHTLY_MAX_FILE_BYTES", 2)
        with (patch.dict(os.environ, NIGHTLY_EDIT_PATHS="lib/*.ex", NIGHTLY_EXCLUDE=""),
              patch.object(nightly, "MAX_FILE", 3)):
            with self.assertRaisesRegex(ValueError, "proposal path or content"):
                nightly.valid_files({"lib/sample.ex": "éé"})

    def test_raw_artifact_cannot_supply_a_title_or_body(self):
        identity = {"repository": "ftes/example", "run": "1", "base": "parent"}
        proposal = identity | {"files": {"lib/sample.ex": "new\n"}, "summary": "Ask @maintainer"}
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ, NIGHTLY_EDIT_PATHS="lib/*.ex", NIGHTLY_EXCLUDE="")):
            path = Path(tmp) / "proposal.json"
            path.write_text(json.dumps(proposal))
            self.assertEqual(nightly.read_proposal(path, identity)[1], "")
            for field in ("title", "body"):
                path.write_text(json.dumps(proposal | {field: "untrusted"}))
                with self.assertRaisesRegex(ValueError, "Expected fields"):
                    nightly.read_proposal(path, identity)

    def test_summary_is_optional_and_bound_to_the_exact_final_edits(self):
        files = {"test/sample.exs": "formatted\n"}
        note = {"files": nightly.fingerprint(files), "summary": "Share the form setup."}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.json"
            self.assertEqual(nightly.recorded_summary(path, files), "")
            path.write_text(json.dumps(note))
            self.assertEqual(nightly.recorded_summary(path, files), note["summary"])
            self.assertEqual(nightly.recorded_summary(path, {"test/sample.exs": "another edit"}), "")
            for content in ("{", json.dumps(note | {"summary": "Ping @maintainer"})):
                path.write_text(content)
                self.assertEqual(nightly.recorded_summary(path, files), "")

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
