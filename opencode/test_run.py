import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import run


class ModelTest(unittest.TestCase):
    def test_model_defaults_to_claude_and_only_allows_known_providers(self):
        with patch.dict(os.environ, OPENCODE_MODEL=""):
            self.assertEqual(run.model(), "claude-agent/claude-opus-5-5")
        with patch.dict(os.environ, OPENCODE_MODEL="claude-agent/opus#high"):
            self.assertEqual(run.model(), "claude-agent/opus#high")
        with patch.dict(os.environ, OPENCODE_MODEL="opencode-go/kimi-k3.1-pro"):
            self.assertEqual(run.model(), "opencode-go/kimi-k3.1-pro")
            with contextlib.redirect_stdout(io.StringIO()) as log:
                self.assertEqual(run.model(claude_only=True), "claude-agent/claude-opus-5-5")
            self.assertIn("::warning::", log.getvalue())
        with patch.dict(os.environ, OPENCODE_MODEL="claude-agent/claude-sonnet-5-5"):
            self.assertEqual(run.model(claude_only=True), "claude-agent/claude-sonnet-5-5")
        for name in ("openai/gpt", "claude-agent/", "claude-agent/a b", "opencode-go/../x", " claude-agent/opus",
                     "claude-agent/opus#"):
            with patch.dict(os.environ, OPENCODE_MODEL=name), self.assertRaisesRegex(ValueError, "OPENCODE_MODEL"):
                run.model()

    def test_session_passes_only_the_selected_providers_credential(self):
        secrets = {"CLAUDE_CODE_OAUTH_TOKEN": "claude", "OPENCODE_API_KEY": "go", "GH_TOKEN": "hidden"}
        with (patch.dict(os.environ, secrets), patch.object(run.subprocess, "run") as login,
              tempfile.TemporaryDirectory() as home):
            env = run.session_env(home, run.config(), "opencode-go/kimi-k3.1-pro")
            login.assert_not_called()
            self.assertEqual(env["OPENCODE_API_KEY"], "go")
            self.assertFalse(env.keys() & {"CLAUDE_CODE_OAUTH_TOKEN", "GH_TOKEN"})

            env = run.session_env(home, run.config(), "claude-agent/claude-sonnet-5-5#high")
            self.assertEqual(login.call_args.args[0][2:5], ["auth", "login", "claude-agent"])
            self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "claude")
            self.assertEqual(env["HOME"], f"{home}/home")
            self.assertFalse(env.keys() & {"OPENCODE_API_KEY", "GH_TOKEN"})
            settings = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(settings["providers"]["claude-agent"]["models"]["claude-sonnet-5-5"]["modelID"],
                             "claude-sonnet-5-5")
        with patch.dict(os.environ, CLAUDE_CODE_OAUTH_TOKEN=""), self.assertRaisesRegex(ValueError, "CLAUDE_CODE"):
            run.session_env("unused", run.config(), "claude-agent/claude-opus-5-5")


class CliResultTest(unittest.TestCase):
    def test_final_object_ignores_a_preamble_and_fence(self):
        self.assertEqual(run.final_object('{"ok": true}'), {"ok": True})
        self.assertEqual(run.final_object('I read it.\n{not json}\n\n```json\n{"a": {"b": "}"}}\n```'),
                         {"a": {"b": "}"}})
        self.assertEqual(run.final_object('Done.\n{\n  "a": [\n    {"b": 1}\n  ]\n}'), {"a": [{"b": 1}]})
        for text in ('', 'No JSON.', '{"ok": true} trailing', '[1]', 'Inline {"ok": true}',
                     '{"members": {"Page": {"new": ["x"]}}, "events": {}',
                     '{\n"members":\n{"Page": {"new": ["x"]}}', '{\n"note": "}",\n"inner":\n{"a": 1}'):
            with self.assertRaises(ValueError):
                run.final_object(text)

    def test_final_completed_step_is_the_only_result(self):
        events = [
            {"type": "step_start"},
            {"type": "text", "part": {"text": "I'll check."}},
            {"type": "step_finish", "part": {"reason": "tool-calls"}},
            {"type": "step_start"},
            {"type": "text", "part": {"text": '{"ok":'}},
            {"type": "text", "part": {"text": "true}"}},
            {"type": "step_finish", "part": {"reason": "stop"}},
        ]
        self.assertEqual(run.result_from_events(map(json.dumps, events)), {"ok": True})
        with self.assertRaisesRegex(ValueError, "did not finish"):
            run.result_from_events(map(json.dumps, events[:-1]))
        with self.assertRaisesRegex(ValueError, "provider.rate-limit"):
            run.result_from_events(map(json.dumps, [*events, {
                "type": "error", "error": {"type": "provider.rate-limit"},
            }]))

    def test_review_reads_only_a_completed_submission_from_a_finished_session(self):
        result = {"summary": "Checked callers.", "open_blocking": 0, "open_non_blocking": 0, "findings": []}
        submission = {"type": "tool_use", "part": {
            "tool": run.REVIEW_OUTPUT_TOOL, "state": {"status": "completed", "input": result},
        }}
        finish = {"type": "step_finish", "part": {"reason": "stop"}}
        events = [
            {"type": "step_start"},
            submission,
            {"type": "step_finish", "part": {"reason": "tool-calls"}},
            {"type": "step_start"},
            {"type": "text", "part": {"text": "Submitted."}},
        ]
        self.assertEqual(run.result_from_events(map(json.dumps, [*events, finish]),
                                                output_tool=run.REVIEW_OUTPUT_TOOL), result)
        with self.assertRaisesRegex(ValueError, "did not finish"):
            run.result_from_events(map(json.dumps, events), output_tool=run.REVIEW_OUTPUT_TOOL)
        with self.assertRaisesRegex(ValueError, "did not submit structured output"):
            run.result_from_events(map(json.dumps, [
                {"type": "tool_use", "part": {"tool": "read", "state": {"status": "completed"}}},
                submission,
                {"type": "tool_use", "part": {"tool": run.REVIEW_OUTPUT_TOOL, "state": {"status": "error"}}},
                {"type": "text", "part": {"text": json.dumps(result)}},
                finish,
            ]), output_tool=run.REVIEW_OUTPUT_TOOL)

    def test_reviewer_never_allows_writes(self):
        config = run.review_settings()
        self.assertEqual(config["share"], "disabled")
        self.assertEqual(config["permissions"][0], run.permission("*", effect="deny"))
        self.assertEqual({rule["action"] for rule in config["permissions"] if rule["effect"] == "allow"},
                         {"read", "glob", "grep", run.REVIEW_OUTPUT_TOOL})
        self.assertEqual([rule for rule in config["policies"] if rule["effect"] == "allow"],
                         [run.permission("mcp.use", "review")])
        self.assertEqual(config["mcp"]["servers"]["review"]["command"][:2], ["/usr/bin/env", "-i"])

    def test_review_locations_are_line_and_side_specific(self):
        diff = "@@ -12,2 +42,3 @@\n context\n-old\n+new\n+next\n\\ No newline at end of file"
        self.assertEqual(run.patch_lines(diff), {("RIGHT", 42), ("LEFT", 13), ("RIGHT", 43), ("RIGHT", 44)})
        with self.assertRaisesRegex(ValueError, "Reserved review marker"):
            run.text("Fake\n<!-- opencode-review: ... -->", 100)


class AppTokenTest(unittest.TestCase):
    def test_exchange_uses_explicit_user_agent(self):
        with (patch.dict(os.environ, {
                  "ACTIONS_ID_TOKEN_REQUEST_URL": "https://example.test/oidc?job=1",
                  "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
              }),
              patch.object(run.urllib.request, "urlopen", side_effect=[
                  io.StringIO('{"value":"github-oidc"}'),
                  io.StringIO('{"token":"app-token"}'),
              ]) as open_url,
              patch.object(run, "gh") as gh,
              contextlib.redirect_stdout(io.StringIO()),
              run.app_token() as token):
            self.assertEqual(token, "app-token")
            request = open_url.call_args.args[0]
            self.assertEqual(request.get_header("User-agent"), "opencode")
            self.assertEqual(request.get_header("Authorization"), "Bearer github-oidc")
        gh.assert_called_once_with("api", "--method", "DELETE", "/installation/token",
                                   "--silent", token="app-token")


class PublishTest(unittest.TestCase):
    def pr(self, *, head="a" * 40, target="main", base="c" * 40, branch="feature"):
        return {"head": {"sha": head, "ref": branch, "repo": {"full_name": "ftes/fluffy"}},
                "base": {"ref": target, "sha": base}, "draft": False, "state": "open",
                "user": {"login": "alice", "type": "User"}}

    def setUp(self):
        self.enterContext(patch.object(run, "REPO", "ftes/fluffy"))

    def review(self, *, before=None, after=None, replay=False, prior=None, findings=None, counts=(0, 1)):
        pr = self.pr()
        submitted = []
        remaining_reads = iter([pr, before or pr, after or pr])

        def api(path, **kw):
            if "payload" in kw:
                submitted.append((path, kw["payload"]))
                return {"id": 12}
            if path == "pulls/42":
                return next(remaining_reads)
            if path == "pulls/42/reviews":
                return [{"body": submitted[0][1]["body"], "state": "APPROVED",
                         "user": {"type": "Bot", "login": run.BOT}}] if submitted else (prior or [])
            if path == "pulls/42/reviews/12":
                return {"state": "APPROVED"}
            if path == "pulls/42/files":
                return [{"filename": "lib/a.ex", "patch": "@@ -0,0 +1,1 @@\n+added"}]
            self.assertEqual(path, "issues/42/comments")
            return []

        with (patch.object(run, "api", side_effect=api),
              patch.object(run, "app_token", return_value=contextlib.nullcontext("app-token")),
              patch.object(run, "agent", return_value={
                  "summary": "Checked calls", "open_blocking": counts[0], "open_non_blocking": counts[1],
                  "findings": findings or [{"path": " lib/a.ex ", "line": 1, "side": "RIGHT",
                                "body": "suggestion (non-blocking): Verify the result"}],
              }) as agent,
              patch.object(run, "snapshot_diff", return_value=("b" * 40, "diff")),
              patch.object(run, "gh") as gh, patch.object(run, "save"), patch.object(run, "context", return_value=pr),
              patch.object(run, "reconcile_reviews") as reconcile,
              contextlib.redirect_stdout(io.StringIO())):
            run.review(42, pr["head"]["sha"], "Review")
            if replay:
                remaining_reads = iter([pr])
                run.review(42, pr["head"]["sha"], "Review")
            agent.assert_called_once()
            self.assertIn("Review mode: full.", agent.call_args.args[0])
            self.assertEqual(agent.call_args.kwargs["output_tool"], run.REVIEW_OUTPUT_TOOL)
            self.assertTrue(any(arg.startswith("query=query(") for arg in gh.call_args.args))
            self.assertEqual(reconcile.call_count, int(before is None and after is None
                                                       and submitted[0][1]["event"] == "APPROVE"))
        return submitted

    def test_review_posts_validated_path_and_marker_once_across_retries(self):
        writes = self.review(replay=True)
        self.assertEqual([path for path, _ in writes], ["pulls/42/reviews"])
        _, review = writes[0]
        self.assertEqual(review["event"], "APPROVE")
        self.assertEqual(review["commit_id"], self.pr()["head"]["sha"])
        self.assertEqual(review["comments"][0]["path"], "lib/a.ex")
        self.assertIn("Checked calls\n\n<!-- opencode-review:", review["body"])

    def finding(self, body, line=1, **kw):
        return {"path": "lib/a.ex", "line": line, "side": "RIGHT", "body": body} | kw

    def test_findings_without_a_usable_location_move_to_the_body_and_keep_the_verdict(self):
        hostile = "issue (blocking): @alice\n```\r</details><!-- hidden\n\n# Title"
        [(_, review)] = self.review(counts=(1, 2), findings=[
            self.finding("note (non-blocking): Inline"), self.finding("note (non-blocking): Duplicate"),
            self.finding(hostile, line=9, path="x\n@bob")])
        self.assertEqual(review["event"], "REQUEST_CHANGES")
        self.assertEqual([comment["body"] for comment in review["comments"]], ["note (non-blocking): Inline"])
        self.assertTrue(review["body"].startswith("**Verdict: Issues found: 1 blocking, 2 non-blocking.**"))
        self.assertIn("\n\n    lib/a.ex:1 (RIGHT)\n    note (non-blocking): Duplicate\n\n", review["body"])
        self.assertIn("\n\n    x\n    @bob:9 (RIGHT)\n    issue (blocking): @alice\n    ```\n    </details><!-- hidden\n"
                      "    \n    # Title\n\nChecked calls", review["body"])

    def test_invalid_labels_block_unless_explicitly_non_blocking(self):
        for body, kind in (("nitpick: Name", "blocking"), ("Not non-blocking: x", "blocking"),
                           ("issue (blocking, non-blocking): x", "blocking"),
                           ("issue (**blocking**, non-blocking): x", "blocking"),
                           ("```suggestion\nx\n```", "blocking"),
                           ("**suggestion (non-blocking, test):** x", "non-blocking")):
            [(_, review)] = self.review(findings=[self.finding(body)])
            self.assertEqual(review["comments"][0]["body"], f"issue ({kind}):\n\n{body}")
            self.assertEqual(review["event"], "REQUEST_CHANGES" if kind == "blocking" else "APPROVE")
            self.assertIn("1 blocking, 0 non" if kind == "blocking" else "(1 non-blocking", review["body"])

    def test_other_malformed_findings_still_fail(self):
        for finding in (self.finding("issue (blocking): Uncounted"), self.finding("note (non-blocking): x", line="1"),
                        self.finding("note (non-blocking): x", side="BOTH"), self.finding("x" * 3001),
                        self.finding("<!-- opencode-review: x -->", line=9)):
            with self.assertRaises(ValueError):
                self.review(findings=[finding])
        with self.assertRaisesRegex(ValueError, "too long"):
            self.review(counts=(30, 0), findings=[self.finding("x" * 3000, line=9)] * 30)

    def test_review_rejects_changed_base_ref_or_sha_before_publishing(self):
        for changed in (self.pr(target="stable"), self.pr(base="d" * 40)):
            self.assertEqual(self.review(before=changed), [])

    def test_stale_approval_is_dismissed_without_reviewing_the_new_head(self):
        writes = self.review(after=self.pr(head="d" * 40))
        self.assertEqual([path for path, _ in writes], ["pulls/42/reviews", "pulls/42/reviews/12/dismissals"])

    def marker(self, pr, *, legacy=False):
        head, target, base = run.snapshot(pr)
        merge_base = "b" * 40
        identity = "" if legacy else f" {hashlib.sha256(target.encode()).hexdigest()} {base}"
        return f"<!-- opencode-review: {head} {merge_base}{identity} -->"

    def test_previous_review_without_matching_recorded_base_requires_full_review(self):
        for legacy in (False, True):
            prior = {"body": self.marker(self.pr(base="e" * 40), legacy=legacy), "state": "APPROVED",
                     "user": {"type": "Bot", "login": run.BOT}}
            self.assertEqual(len(self.review(prior=[prior])), 1)

    def test_reconciliation_dismisses_superseded_app_verdicts_before_model_access(self):
        pr = self.pr()
        app = {"login": run.BOT}
        reviews = [
            {"id": 1, "body": self.marker(self.pr(head="e" * 40)), "state": "APPROVED", "user": app},
            {"id": 2, "body": self.marker(self.pr(target="stable")), "state": "CHANGES_REQUESTED", "user": app},
            {"id": 3, "body": self.marker(pr), "state": "APPROVED", "user": app},
            {"id": 4, "body": self.marker(self.pr(target="stable")), "state": "APPROVED", "user": {"login": "alice"}},
        ]
        with (patch.object(run, "api", side_effect=[pr, reviews, pr]),
              patch.object(run, "app_token", return_value=contextlib.nullcontext("token")),
              patch.object(run, "snapshot_diff", return_value=("base", b"@@ -20 +20 @@\n-old\n+new\n")),
              patch.object(run, "reviewed_diff", return_value=b"@@ -1 +1 @@\n-old\n+new\n"),
              patch.object(run, "dismiss_review") as dismiss, patch.object(run, "agent") as agent):
            run.reconcile_reviews(42)
        self.assertEqual([call.args for call in dismiss.call_args_list],
                         [(42, 1, "token", run.STALE_VERDICT), (42, 2, "token", run.STALE_VERDICT)])
        agent.assert_not_called()

    def test_legacy_verdicts_only_dismissed_for_verified_retarget_or_replacement(self):
        pr = self.pr()
        head, _, _ = run.snapshot(pr)
        legacy = {"type": "Bot", "login": run.LEGACY_BOT}
        approval = {"id": 10, "body": "Verdict: OK to merge.", "state": "APPROVED",
                    "user": legacy, "commit_id": head, "submitted_at": "2026-11-26T10:00:00Z"}
        older_approval = dict(approval, id=14, commit_id="d" * 40)
        request = {"id": 11, "body": "Verdict: Issues found: 1 blocking, 0 non-blocking.",
                   "state": "CHANGES_REQUESTED", "user": legacy, "commit_id": "d" * 40}
        other_approval = dict(approval, id=12, body="An unrelated review")
        current = {"id": 13, "body": self.marker(pr), "state": "APPROVED", "user": {"login": run.BOT}}

        for retarget, new_review, expected in (
            (None, [], []),
            ("2026-11-26T09:59:00Z", [], []),
            ("2026-11-26T10:01:00Z", [], [(10, run.STALE_VERDICT), (14, run.STALE_VERDICT)]),
            (None, [current], [(11, run.REPLACED_VERDICT)]),
        ):
            reviews = [approval, request, other_approval, older_approval, *new_review]
            with (patch.object(run, "api", side_effect=[pr, reviews, pr]),
                  patch.object(run, "app_token", return_value=contextlib.nullcontext("token")),
                  patch.object(run, "last_retarget", return_value=retarget) as timeline,
                  patch.object(run, "dismiss_review") as dismiss):
                run.reconcile_reviews(42)
            timeline.assert_called_once_with(42, "main")
            self.assertEqual([call.args for call in dismiss.call_args_list],
                             [(42, review_id, "token", message) for review_id, message in expected])

    def test_draft_retarget_is_read_from_timeline_when_ready(self):
        draft = self.pr(target="stable") | {"draft": True}
        ready = draft | {"draft": False}
        approval = {
            "id": 1, "body": "Verdict: OK to merge.", "state": "APPROVED",
            "user": {"type": "Bot", "login": run.LEGACY_BOT}, "commit_id": ready["head"]["sha"],
            "submitted_at": "2026-11-26T10:00:00Z",
        }
        with (patch.object(run, "api", side_effect=[draft, ready, [approval], ready]),
              patch.object(run, "gh", return_value='{"createdAt":"2026-11-26T10:01:00Z","currentRefName":"stable"}') as gh,
              patch.object(run, "app_token", return_value=contextlib.nullcontext("token")),
              patch.object(run, "dismiss_review") as dismiss):
            run.reconcile_reviews(42)
            dismiss.assert_not_called()
            run.reconcile_reviews(42)
        self.assertTrue(any("BASE_REF_CHANGED_EVENT" in arg for arg in gh.call_args.args))
        dismiss.assert_called_once_with(42, 1, "token", run.STALE_VERDICT)

    def test_same_base_unchanged_diff_keeps_verdict_and_skips_model(self):
        pr = self.pr()
        previous = {"id": 1, "body": self.marker(self.pr(head="e" * 40)), "state": "APPROVED",
                    "user": {"type": "Bot", "login": run.BOT}}
        with (patch.object(run, "api", side_effect=[pr, [previous], pr, [], [previous]]),
              patch.object(run, "snapshot_diff", return_value=("b" * 40, b"same diff")),
              patch.object(run, "reviewed_diff", return_value=b"same diff"),
              patch.object(run, "app_token") as token, patch.object(run, "agent") as agent,
              contextlib.redirect_stdout(io.StringIO())):
            run.reconcile_reviews(42)
            run.review(42, pr["head"]["sha"], "Review")
        token.assert_not_called()
        agent.assert_not_called()

    def test_unchanged_diff_retires_legacy_block_only_if_latest_verdict_approves(self):
        pr = self.pr()
        legacy = {"id": 1, "state": "CHANGES_REQUESTED", "user": {"type": "Bot", "login": run.LEGACY_BOT},
                  "body": "Verdict: Issues found: 1 blocking, 0 non-blocking."}
        approval = {"id": 2, "state": "APPROVED", "user": {"login": run.BOT},
                    "body": self.marker(self.pr(head="e" * 40))}
        request = dict(approval, id=3, state="CHANGES_REQUESTED", body=self.marker(pr))
        for newest in ([], [request]):
            with (patch.object(run, "api", side_effect=[pr, [legacy, approval, *newest], pr]),
                  patch.object(run, "snapshot_diff", return_value=("b" * 40, b"same diff")),
                  patch.object(run, "reviewed_diff", return_value=b"same diff"),
                  patch.object(run, "app_token", return_value=contextlib.nullcontext("token")),
                  patch.object(run, "dismiss_review") as dismiss):
                run.reconcile_reviews(42)
            if newest:
                dismiss.assert_not_called()
            else:
                dismiss.assert_called_once_with(42, 1, "token", run.REPLACED_VERDICT)
