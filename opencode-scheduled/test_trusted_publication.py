from contextlib import chdir, nullcontext
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import scheduled
import trusted_publication as publication


class PublicationTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(chdir(root))
        repo = "owner/project"
        self.enterContext(patch.object(scheduled, "REPO", repo))
        self.enterContext(patch.object(publication, "REPO", repo))
        scheduled.git("init", "--quiet")
        scheduled.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                      "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "Base")
        parent = scheduled.git("rev-parse", "HEAD")
        self.refs = {"main": parent}
        self.prs = {}
        self.enterContext(patch.object(publication, "remote_head", side_effect=self.refs.get))
        self.enterContext(patch.object(publication, "branch_prs", side_effect=self.prs.get))
        self.token = self.enterContext(patch.object(publication, "app_token", return_value=nullcontext("token")))
        self.push = self.enterContext(patch.object(publication, "push", side_effect=self.create_branch))
        self.api = self.enterContext(patch.object(publication, "api", side_effect=self.create_pr))
        self.args = dict(repository=repo, base="main", parent=parent, branch="update/1",
                         aliases=("legacy/1",), title="Update", body="Checked", commit_body="Version 1")
        Path("version").write_text("1")
        scheduled.git("add", "version")
        Path("version").write_text("unstaged")

    def create_branch(self, branch, token, expected, *, source):
        self.assertEqual((token, expected), ("token", ""))
        self.assertNotIn(branch, self.refs)
        self.assertEqual(scheduled.git("show", f"{source}:version"), "1")
        self.refs[branch] = source

    def create_pr(self, path, *, method, token, payload):
        self.assertEqual((path, method, token), ("pulls", "POST", "token"))
        self.assertTrue(payload["draft"])
        def revision(branch):
            return dict(ref=branch, sha=self.refs[branch], repo={"full_name": self.args["repository"]})

        return dict(head=revision(payload["head"]), base=revision(payload["base"]),
                    user={"type": "Bot", "login": scheduled.BOT}, draft=True, state="open", html_url="pr-url")

    def test_publishes_only_the_index(self):
        self.assertEqual(publication.publish_draft(**self.args), "pr-url")

    def test_closed_alias_pr_prevents_publication(self):
        self.prs["legacy/1"] = [{"state": "closed"}]
        self.assertIsNone(publication.publish_draft(**self.args))
        self.token.assert_not_called()

    def test_orphan_target_requires_manual_recovery(self):
        self.refs["update/1"] = self.refs["main"]
        with self.assertRaisesRegex(ValueError, "exists without a PR"):
            publication.publish_draft(**self.args)
        self.token.assert_not_called()

    def test_base_race_after_push_stops_pr_creation(self):
        def race(*args, **kwargs):
            self.create_branch(*args, **kwargs)
            self.refs["main"] = "b" * 40

        self.push.side_effect = race
        with self.assertRaisesRegex(ValueError, "refs moved"):
            publication.publish_draft(**self.args)
        self.api.assert_not_called()

    def test_rejects_mismatched_created_head(self):
        def wrong_head(*args, **kwargs):
            pr = self.create_pr(*args, **kwargs)
            pr["head"]["sha"] = self.refs["main"]
            return pr

        self.api.side_effect = wrong_head
        with self.assertRaisesRegex(ValueError, "Unexpected publication PR"):
            publication.publish_draft(**self.args)


class AvailabilityCliTest(unittest.TestCase):
    def test_stdout_distinguishes_available_and_occupied_from_failure(self):
        script = Path(publication.__file__).with_name("available.py")
        with tempfile.TemporaryDirectory() as root:
            gh = Path(root, "gh")
            gh.write_text("""#!/bin/sh
case "$2" in
    */matching-refs/heads/taken) echo '[{"ref":"refs/heads/taken","object":{"sha":"abc"}}]' ;;
    */matching-refs/heads/error) exit 1 ;;
    *) echo '[]' ;;
esac
""")
            gh.chmod(0o755)
            env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", GITHUB_REPOSITORY="owner/project")
            for alias, success, stdout in (("free", True, "true\n"), ("taken", True, "false\n"),
                                           ("error", False, "")):
                with self.subTest(alias=alias):
                    result = subprocess.run([sys.executable, "-I", "-B", script, "target", alias],
                                            env=env, cwd=root, text=True, capture_output=True)
                    self.assertEqual(result.returncode == 0, success, result.stderr)
                    self.assertEqual(result.stdout, stdout)
