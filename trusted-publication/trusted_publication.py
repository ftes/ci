"""Publish an already validated Git index from a trusted checkout."""

import re
import sys

from publication import (HEX_SHA, REPO, api, app_token, branch_prs, commit, git,
                       published_pr_matches, push, ref, remote_head, require)


def available(branch, *, aliases=(), publishing=False):
    """Any same-repository PR (including closed), or branch, reserves its name."""
    for candidate in (branch, *aliases):
        git("check-ref-format", ref(candidate))
        if branch_prs(candidate):
            print(f"A PR already handled {candidate}.", file=sys.stderr)
            return False
        if remote_head(candidate) is not None:
            require(not (publishing and candidate == branch),
                    f"Incomplete publication: {branch} exists without a PR. Inspect its parent "
                    "and tree against the checked artifact before manually opening a draft.")
            print(f"Branch {candidate} already exists.", file=sys.stderr)
            return False
    return True


def publish_draft(*, repository, base, parent, branch, aliases=(), title, body, commit_body):
    """Commit the checked index. Return the draft URL, or None if previously handled."""
    require(repository == REPO and REPO, "Unexpected target repository")
    require(re.fullmatch(HEX_SHA, parent) and git("rev-parse", "HEAD") == parent,
            "Unexpected checkout parent")
    git("check-ref-format", ref(base))
    require(remote_head(base) == parent, "The publication base moved")
    if not available(branch, aliases=aliases, publishing=True):
        return None
    sha = commit(title, commit_body, parent)
    with app_token() as token:
        if not available(branch, aliases=aliases, publishing=True):
            return None
        require(remote_head(base) == parent, "The publication base moved")
        push(branch, token, "", source=sha)
        require(not branch_prs(branch) and all(available(alias) for alias in aliases),
                f"Concurrent publication after pushing {branch}; inspect it before retrying")

        def check_refs():
            require(remote_head(base) == parent and remote_head(branch) == sha,
                    "The publication refs moved; inspect the branch before retrying")

        check_refs()
        pr = api("pulls", method="POST", token=token,
                 payload={"head": branch, "base": base, "title": title, "body": body, "draft": True})
        require(published_pr_matches(pr, branch, sha, parent, base=base)
                and pr["draft"] and pr["state"] == "open",
                "Unexpected publication PR; inspect it before retrying")
        check_refs()
        return pr["html_url"]
