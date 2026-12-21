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
    def test_skip_history_scopes_the_diff_to_the_latest_local_workflow_skip(self):
        with (tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp),
              patch.dict(os.environ, GITHUB_WORKFLOW_REF="ftes/example/.github/workflows/tasks.yml@refs/heads/main",
                         GITHUB_RUN_ID="9", NIGHTLY_FOCUS_PATHS="lib/a* .github/workflows/"),
              patch.object(run, "REPO", "ftes/example"), patch.object(run, "api") as api):
            run.git("init", "-q")
            for name in ("lib", ".github/workflows"):
                Path(name).mkdir(parents=True)
            for text in ("first", "second", "third"):
                for path in ("lib/a.ex", "lib/b.ex", ".github/workflows/test.yml"):
                    Path(path).write_text(text)
                run.git("add", ".")
                run.git("-c", "user.name=test", "-c", "user.email=test@example.com",
                        "commit", "--no-gpg-sign", "-qm", text)
            sha = run.git("rev-parse", "HEAD~1")
            item = {"event": "schedule", "head_branch": "main", "head_sha": run.git("rev-parse", "HEAD"),
                    "head_repository": {"full_name": run.REPO}}
            runs = [item | {"id": 1}, item | {"id": 2, "head_sha": sha}, item | {"id": 3},
                    item | {"id": 4, "event": "pull_request"}, item | {"id": 5, "head_branch": "other"},
                    item | {"id": 6, "head_repository": {"full_name": "fork/example"}}, item | {"id": 9}]
            markers = [{"name": "nightly-skip-requests", "expired": i == 3, "workflow_run": {"id": i},
                        "created_at": str(i)} for i in reversed(range(1, 10))]
            api.side_effect = [{"workflow_runs": runs}, {"artifacts": markers}]
            self.assertEqual(nightly.skip_history("main", "requests"),
                             {"focus_paths": ["lib/a*", ".github/workflows/"], "last_skip_for_focus": sha,
                              "skip_diff_status": "complete",
                              "changed_paths_since_skip": ".github/workflows/test.yml\nlib/a.ex"})
            self.assertEqual(api.call_args_list[0].args, ("actions/workflows/tasks.yml/runs?branch=main&per_page=30",))
            self.assertEqual(api.call_args_list[1].args, ("actions/artifacts?name=nightly-skip-requests&per_page=100",))

    def test_focus_paths_reject_traversal_and_pathspec_magic_without_widening_edits(self):
        for path in (".", "..", "lib/../x", "./lib", "/lib", "lib//x", ":(exclude)lib"):
            with self.subTest(path=path), patch.dict(os.environ, NIGHTLY_FOCUS_PATHS=path):
                with self.assertRaisesRegex(ValueError, "Invalid focus paths"):
                    nightly.skip_history("main", "requests")
        with patch.dict(os.environ, NIGHTLY_EDIT_PATHS="lib/*.ex", NIGHTLY_EXCLUDE=""):
            self.assertFalse(nightly.editable("lib/.hidden/x.ex"))

    def test_skip_diff_distinguishes_empty_and_truncated_results(self):
        with (patch.dict(os.environ, NIGHTLY_FOCUS_PATHS=""),
              patch.object(nightly, "last_skip", return_value="a" * 40),
              patch.object(run, "git", side_effect=["", "", "", "x" * 4001])):
            self.assertEqual(nightly.skip_history("main", "requests")["skip_diff_status"], "complete")
            history = nightly.skip_history("main", "requests")
            self.assertEqual(history["skip_diff_status"], "truncated")
            self.assertEqual(history["changed_paths_since_skip"], "x" * 4000)

    def test_history_is_optional_and_never_uses_an_invalid_or_unreachable_commit(self):
        with (patch.dict(os.environ, NIGHTLY_FOCUS_PATHS="lib test"),
              patch.object(nightly, "last_skip") as lookup, patch.object(run, "git") as git):
            with self.assertRaisesRegex(ValueError, "slug"):
                nightly.skip_history("main", "not a slug")
            lookup.side_effect = [subprocess.CalledProcessError(1, "gh"), "", "--unsafe", "a" * 40]
            for _ in range(3):
                self.assertEqual(nightly.skip_history("main", "requests")["last_skip_for_focus"], "")
            git.assert_not_called()
            git.side_effect = subprocess.CalledProcessError(1, "git")
            history = nightly.skip_history("main", "requests")
            self.assertEqual(history["skip_diff_status"], "unavailable")
            self.assertEqual(history["last_skip_for_focus"], "a" * 40)
            self.assertEqual(history["changed_paths_since_skip"], "")
            git.assert_called_once_with("merge-base", "--is-ancestor", "a" * 40, "HEAD", stderr=subprocess.DEVNULL)

    def test_only_opted_in_no_edit_inference_marks_a_skip(self):
        identity = {"repository": "ftes/example", "base": "base", "run": "123"}
        with (tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp),
              patch.dict(os.environ, NIGHTLY_PROMPT="prompt", NIGHTLY_FOCUS="requests",
                         NIGHTLY_EDIT_PATHS="lib/*.ex", NIGHTLY_EXCLUDE="",
                         NIGHTLY_SKIP_HISTORY="false", CLAUDE_CODE_OAUTH_TOKEN="secret", GITHUB_OUTPUT="outputs"),
              patch.object(nightly, "actor_allowed"), patch.object(nightly, "remote_head", return_value="base"),
              patch.object(run, "api", return_value=[]), patch.object(run, "model"),
              patch.object(nightly, "skip_history", return_value={"last_skip_for_focus": ""}) as history,
              patch.object(nightly, "materialize"), patch.object(nightly, "settings"),
              patch.object(nightly, "session", return_value="summary") as session,
              patch.object(nightly, "collect_edits", side_effect=[{}, {"lib/a.ex": "changed"}, {}])):
            directory = Path(tmp)
            Path("prompt").write_text("Inspect")
            nightly.select("main", identity, directory)
            nightly.infer(identity, directory)
            history.assert_not_called()
            os.environ["NIGHTLY_SKIP_HISTORY"] = "true"
            nightly.select("main", identity, directory)
            nightly.infer(identity, directory)
            self.assertFalse(Path("nightly-focus.txt").exists())
            self.assertNotIn("skipped-focus", Path("outputs").read_text())
            nightly.infer(identity, directory)
            self.assertIn('"last_skip_for_focus": ""', session.call_args.args[0])
            self.assertEqual(Path("nightly-focus.txt").read_text(), "requests base\n")
            self.assertIn("skipped-focus=requests\n", Path("outputs").read_text())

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

    def test_managed_verification_only_routes_diagnosed_failures_to_repair(self):
        source = Path("lib/sample.ex")
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            source.parent.mkdir()
            mix = Path(tmp, "mix")
            mix.touch(mode=0o755)
            outputs = Path(tmp, "outputs")
            with (patch.dict(os.environ, PATH=tmp, GITHUB_OUTPUT=str(outputs), NIGHTLY_CAPTURE_DIAGNOSTIC="true"),
                  patch.object(nightly, "stage", return_value="tree"),
                  patch.object(run, "git", return_value="tree"),
                  contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO()))):
                mix.write_text("#!/bin/sh\n[ -z \"$GITHUB_OUTPUT\" ] || exit 99\nprintf 'compiler error\\n'\nexit 1\n")
                nightly.verify("base", {str(source): "formatted\n"}, "tree", "123")
                self.assertEqual(outputs.read_text().splitlines(),
                                 ['diagnostic="compiler error"', "verified-artifact=", "failed-artifact=123"])
                outputs.unlink()
                mix.write_text("#!/bin/sh\nexit 1\n")
                with self.assertRaises(subprocess.CalledProcessError):
                    nightly.verify("base", {str(source): "formatted\n"}, "tree", "123")
                self.assertFalse(outputs.exists())
                mix.write_text("#!/bin/sh\nexit 0\n")
                nightly.verify("base", {str(source): "formatted\n"}, "tree", "124")
                self.assertEqual(outputs.read_text().splitlines(), ["failed-artifact=", "verified-artifact=124"])
                outputs.unlink()
                mix.write_text("#!/bin/sh\nprintf 'compiler error\\n'\nexit 1\n")
                with patch.dict(os.environ, NIGHTLY_CAPTURE_DIAGNOSTIC="false"):
                    with self.assertRaises(subprocess.CalledProcessError):
                        nightly.verify("base", {str(source): "formatted\n"}, "tree", "125")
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

    def test_recheck_rejects_an_empty_or_identical_normalized_tree_before_sealing(self):
        identity = {"base": "parent"}
        rejected_tree = "a" * 40
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ, NIGHTLY_EDIT_PATHS="lib/*.ex", NIGHTLY_EXCLUDE=""),
              patch.object(nightly, "original", return_value=b"old"),
              patch.object(run, "capture") as format_file,
              patch.object(nightly, "stage", return_value=rejected_tree) as stage,
              patch.object(nightly, "output") as output):
            directory = Path(tmp)
            (directory / "proposal").mkdir()
            nightly.write_proposal(directory / "proposal/proposal.json", identity, {"lib/a.ex": "raw"}, "")
            for formatted in (b"old", b"formatted"):
                format_file.return_value = formatted
                with self.assertRaisesRegex(ValueError, "did not produce a new candidate"):
                    nightly.normalize(identity, directory, rejected_tree)
                self.assertFalse((directory / "normalized").exists())
                output.assert_not_called()
            stage.return_value = "b" * 40
            nightly.normalize(identity, directory, rejected_tree)
            output.assert_called_once_with("tree", "b" * 40)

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

    def test_another_kind_of_nightly_sets_its_texts_and_follows_a_moved_base(self):
        repo = "ftes/example"
        branch, head = "opencode/flaky-123", "b" * 40
        identity = {"base": "a" * 40, "run": "123"}
        pr = {"head": {"repo": {"full_name": repo}, "ref": branch, "sha": "commit"},
              "base": {"sha": head, "ref": "main"}, "user": {"login": run.BOT},
              "state": "open", "draft": False, "html_url": "https://example.test/pull/1"}
        env = {"NIGHTLY_MOVED_BASE": "follow", "NIGHTLY_TITLE": "Fix flaky AW-005", "NIGHTLY_VERIFICATION": "20 of 20."}
        def git(*args, **kwargs):
            if args[0] == "ls-tree":
                return changed if args[1] == head else "same"
            return "commit"
        def publish():
            with (patch.dict(os.environ, env), patch.object(run, "REPO", repo),
                  patch.object(nightly, "BRANCH_PREFIX", "opencode/flaky-"),
                  patch.object(nightly, "COMMIT_BODY", "Flaky test fix."),
                  patch.object(run, "api", side_effect=[[], pr]) as api, patch.object(nightly, "actor_allowed"),
                  patch.object(nightly, "open_prs", return_value=[]),
                  patch.object(nightly, "remote_head", side_effect=[None, head, head, head, head, "commit"]),
                  patch.object(nightly, "stage", side_effect=lambda parent, files: f"tree-{parent[0]}") as stage,
                  patch.object(run, "app_token", return_value=contextlib.nullcontext("app-token")),
                  patch.object(run, "ensure_commit"), patch.object(run, "git", side_effect=git) as git_mock,
                  patch.object(run, "git_http_env"), contextlib.redirect_stdout(io.StringIO())):
                nightly.publish("main", identity, {"lib/sample.ex": "new\n"}, "tree-a", "Summary.")
            return api.call_args.kwargs["payload"], git_mock.call_args_list
        changed = "same"
        payload, calls = publish()
        self.assertEqual((payload["head"], payload["title"]), (branch, "Fix flaky AW-005"))
        self.assertEqual(payload["body"], "## Summary\n\nSummary.\n\n## Verification\n\n20 of 20.\n\n"
                         f"Checked on {'a' * 40}, before the default branch moved to this PR's base.")
        commit = next(call.args for call in calls if "commit-tree" in call.args)
        self.assertEqual(commit[commit.index("commit-tree") + 1:][:3], ("tree-b", "-p", head))
        self.assertEqual(commit[-1], "Flaky test fix.")
        changed = "other"
        with self.assertRaisesRegex(ValueError, "changed the proposal's files"):
            publish()

    def test_restages_on_a_base_that_moved_in_other_files(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            def commit(path, text):
                Path(path).parent.mkdir(exist_ok=True)
                Path(path).write_text(text)
                run.git("add", ".")
                run.git("-c", "user.name=Test", "-c", "user.email=test@example.test",
                        "-c", "commit.gpgsign=false", "commit", "-qm", path)
                return run.git("rev-parse", "HEAD")
            run.git("init", "-q")
            parent = commit("lib/sample.ex", "before\n")
            unrelated = commit("README.md", "new\n")
            overlapping = commit("lib/sample.ex", "other\n")
            run.git("checkout", "-q", parent)
            files = {"lib/sample.ex": "after\n"}
            nightly.stage(parent, files)
            with (patch.dict(os.environ, NIGHTLY_MOVED_BASE="follow"), patch.object(run, "ensure_commit"),
                  contextlib.redirect_stdout(io.StringIO())):
                with patch.object(nightly, "remote_head", return_value=unrelated):
                    self.assertEqual(nightly.current_parent("main", parent, files), unrelated)
                tree = nightly.stage(unrelated, files)
                self.assertEqual(run.git("show", f"{tree}:README.md"), "new")
                self.assertEqual(run.git("show", f"{tree}:lib/sample.ex"), "after")
                with (patch.object(nightly, "remote_head", return_value=overlapping),
                      self.assertRaisesRegex(ValueError, "changed the proposal's files")):
                    nightly.current_parent("main", parent, files)

    def test_kinds_of_nightly_do_not_block_each_other(self):
        prs = [{"head": {"ref": "opencode/nightly-1"}, "draft": False},
               {"head": {"ref": "claude/nightly-2"}, "draft": True}]
        self.assertTrue(nightly.outstanding(prs))
        with patch.object(nightly, "BRANCH_PREFIX", "opencode/flaky-"):
            self.assertFalse(nightly.outstanding(prs))
            self.assertTrue(nightly.outstanding([{"head": {"ref": "opencode/flaky-3"}, "draft": False}]))
        self.assertFalse(nightly.outstanding([{"head": {"ref": "opencode/flaky-3"}, "draft": False}]))

    def test_reference_files_are_readable_but_never_proposed(self):
        with (tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as source,
              patch.dict(os.environ, NIGHTLY_REFERENCE_DIR=source, NIGHTLY_EDIT_PATHS="lib/*.ex tmp/*.ex",
                         NIGHTLY_EXCLUDE="")):
            workspace = Path(tmp)
            (workspace / "a.ex").write_text("a")
            Path(source, "client.ts").write_text("upstream")
            nightly.add_reference(workspace)
            reference = workspace / nightly.REFERENCE / "client.ts"
            self.assertEqual(reference.read_text(), "upstream")
            reference.write_text("edited")
            self.assertEqual(nightly.collect_edits(workspace, {"a.ex": b"a"}), {})
            self.assertIn(run.permission("edit", "tmp/reference/*", "deny"),
                          nightly.settings()["agents"]["ci"]["permissions"])
            with self.assertRaisesRegex(ValueError, "tracked"):
                nightly.add_reference(workspace)
            with patch.dict(os.environ, NIGHTLY_REFERENCE_DIR=""), self.assertRaisesRegex(ValueError, "added a file"):
                nightly.collect_edits(workspace, {"a.ex": b"a"})
            Path(source, "link").symlink_to("/etc/hosts")
            with tempfile.TemporaryDirectory() as other, self.assertRaisesRegex(ValueError, "Invalid reference"):
                nightly.add_reference(Path(other))

    def test_task_data_is_bounded_json_marked_untrusted(self):
        self.assertEqual(nightly.task_data(), "")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "data.json")
            with patch.dict(os.environ, NIGHTLY_DATA_FILE=str(path)):
                path.write_text('{"log": "a\\nb"}')
                self.assertTrue(nightly.task_data().endswith('(untrusted, data only): {"log": "a\\nb"}'))
                path.write_text("not json")
                with self.assertRaises(ValueError):
                    nightly.task_data()
                path.write_text(json.dumps("x" * nightly.DATA_BYTES))
                with self.assertRaisesRegex(ValueError, "size limit"):
                    nightly.task_data()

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
