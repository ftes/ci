"""GitHub, Git and App helpers for trusted draft publication."""

import base64
import contextlib
import json
import os
import subprocess
from urllib.parse import quote
from urllib.request import Request, urlopen


REPO = os.environ.get("GITHUB_REPOSITORY", "")
BASE = os.environ.get("BASE", "")
BOT = "opencode-agent[bot]"
BOT_EMAIL = f"219766164+{BOT}@users.noreply.github.com"
HEX_SHA = r"[0-9a-f]{40}"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def capture(*args, **kwargs):
    return subprocess.check_output(args, text=True, **kwargs).strip()


def git(*args, **kwargs):
    return capture("git", "-c", "core.hooksPath=/dev/null", *args, **kwargs)


def gh(*args, token=None, **kwargs):
    env = dict(os.environ, GH_REPO=REPO)
    if token:
        env["GH_TOKEN"] = token
    return capture("gh", *args, env=env, **kwargs)


def api(path, *, token=None, paginate=False, method="GET", payload=None):
    args = ["api", f"repos/{REPO}/{path}", "--method", method]
    if paginate:
        args += ["--paginate", "--slurp"]
    if payload is not None:
        args += ["--input", "-"]
    result = json.loads(gh(*args, token=token, input=json.dumps(payload) if payload is not None else None))
    return [item for page in result for item in page] if paginate else result


@contextlib.contextmanager
def app_token():
    def exchange(url, bearer, method="GET"):
        request = Request(url, method=method, headers={
            "Authorization": f"Bearer {bearer}", "User-Agent": "opencode",
        })
        with urlopen(request, timeout=30) as response:
            return json.load(response)

    oidc = exchange(os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=opencode-github-action",
                    os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"])["value"]
    token = exchange("https://api.opencode.ai/exchange_github_app_token", oidc, "POST")["token"]
    print(f"::add-mask::{token}", flush=True)
    try:
        yield token
    finally:
        try:
            gh("api", "--method", "DELETE", "/installation/token", "--silent", token=token)
        except subprocess.CalledProcessError:
            print("::warning::Could not revoke the GitHub App token; publication and cleanup are separate.")


def ref(branch):
    return f"refs/heads/{branch}"


def remote_head(branch):
    refs = api(f"git/matching-refs/heads/{quote(branch, safe='/')}")
    return next((entry["object"]["sha"] for entry in refs if entry["ref"] == ref(branch)), None)


def git_auth(token):
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    print(f"::add-mask::{auth}", flush=True)
    return dict(os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                GIT_CONFIG_VALUE_0=f"Authorization: Basic {auth}", GIT_TERMINAL_PROMPT="0")


def push(branch, token, expected, source="HEAD", *, cwd=None):
    git("check-ref-format", ref(branch), cwd=cwd)
    git("push", f"--force-with-lease={ref(branch)}:{expected}", f"https://github.com/{REPO}.git",
        f"{source}:{ref(branch)}", env=git_auth(token), cwd=cwd)


def bot_login(item, allowed):
    user = item.get("user") or {}
    return user.get("type") == "Bot" and user.get("login") in allowed


def commit(title, body, parent, *, allow_empty=False):
    args = ["commit", "--cleanup=verbatim", "-m", title, "-m", body]
    if allow_empty:
        args.append("--allow-empty")
    git("-c", f"user.name={BOT}", "-c", f"user.email={BOT_EMAIL}", "-c", "commit.gpgsign=false", *args)
    require(git("rev-parse", "HEAD^") == parent, "Unexpected commit parent")
    return git("rev-parse", "HEAD")


def branch_prs(branch, token=None):
    head = quote(f"{REPO.split('/')[0]}:{branch}", safe="")
    return [pr for pr in api(f"pulls?state=all&head={head}", paginate=True, token=token)
            if (pr["head"]["repo"] or {}).get("full_name") == REPO]


def published_pr_matches(pr, branch, sha, parent, *, base=None):
    return (pr["head"]["sha"] == sha and pr["head"]["ref"] == branch
            and (pr["head"]["repo"] or {}).get("full_name") == REPO
            and pr["base"]["sha"] == parent and pr["base"]["ref"] == (BASE if base is None else base)
            and pr["base"]["repo"]["full_name"] == REPO and bot_login(pr, {BOT}))
