"""Review a data-only PR snapshot without checking out or running candidate code."""

import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import run
import structured_output


MAX_CONTEXT = 256 * 1024
MAX_SOURCE_FILE = 32 * 1024
MAX_RESULT = 512 * 1024
TEXT_DIFF_ARGS = ("diff", "--no-ext-diff", "--no-textconv")


def request(event):
    source = event["workflow_run"]
    match = re.fullmatch(r"Review ([1-9][0-9]*) (opened|synchronize|ready_for_review|reopened|edited)",
                         source["display_title"])
    # The signal can be edited by a PR. Trust GitHub's association and exact run head, not its title alone.
    if (not match or source["event"] != "pull_request" or source["conclusion"] != "success"
            or source["path"] != ".github/workflows/opencode-review.yml"
            or (source.get("head_repository") or {}).get("full_name") != run.REPO
            or not re.fullmatch(r"[0-9a-f]{40}", source["head_sha"])):
        return
    number = int(match[1])
    repo_id = event["repository"]["id"]
    if any(pr["number"] == number and (pr["head"].get("repo") or {}).get("id") == repo_id
           for pr in source["pull_requests"]):
        return number, source["head_sha"], source["head_branch"], match[2] == "edited"


def candidate(number, head, branch):
    pr = run.api(f"pulls/{number}")
    expected = run.snapshot(pr)
    author = pr["user"]
    if (expected[0] == head and pr["head"]["ref"] == branch and run.active_review(pr, expected)
            and (author["type"] != "Bot" or author["login"] in run.REVIEW_BOTS)):
        return pr


def changed_sources(base, head, budget):
    names = run.git("diff", "--name-only", "-z", "--no-renames", "--diff-filter=AMT", base, head, raw=True)
    sources = {}
    for name in names.split(b"\0")[:-1]:
        path = os.fsdecode(name)
        entry = run.git("--literal-pathspecs", "ls-tree", "-z", "-l", head, "--", path, raw=True)
        mode, kind, oid, size = entry.split(b"\t", 1)[0].split()
        if kind != b"blob" or mode not in (b"100644", b"100755") or int(size) > MAX_SOURCE_FILE:
            continue
        blob = run.git("cat-file", "blob", oid.decode(), raw=True)
        if b"\0" in blob:
            continue
        try:
            source = blob.decode()
        except UnicodeDecodeError:
            continue
        cost = len(json.dumps({path: source})) + 2
        if cost <= budget:
            budget -= cost
            sources[path] = source
    return sources


def prepare(number, pr, retargeted, directory):
    expected = run.snapshot(pr)
    head = expected[0]
    base, full = run.snapshot_diff(pr)
    marker = run.snapshot_marker(expected, base)
    previous, active = run.previous_review(number)
    if active and previous == marker:
        return False
    if active and not retargeted and previous[2:] == marker[2:]:
        try:
            if run.reviewed_diff(previous) == full:
                print("Same changes as the previous review; skipping.")
                return False
        except subprocess.CalledProcessError:
            print("Could not verify unchanged diff for the previous review.")
    run.CONTEXT = directory / "review-context"
    run.CONTEXT.mkdir(exist_ok=True)
    if not run.active_review(run.context(number), expected):
        return False
    data = {"pr": json.loads((run.CONTEXT / f"{number}.json").read_text()),
            "resolved_threads": run.resolved_threads(number),
            "diff": run.git(*TEXT_DIFF_ARGS, base, head, raw=True).decode(errors="replace")}
    budget = MAX_CONTEXT - len(json.dumps(data)) - 64
    run.check(budget >= 0, "PR review context is too large; review this PR manually.")
    data["changed_source"] = changed_sources(base, head, budget)
    (directory / "review-input.json").write_text(json.dumps({"number": number, "snapshot": expected, "data": data}))
    return True


def infer(data):
    run.check(not any(os.environ.get(key) for key in ("ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")),
              "Snapshot review inference must not have OIDC")
    name = run.model(claude_only=True)
    settings = run.config()
    settings["permissions"] = [run.permission("*", effect="deny")]
    settings["policies"].append(run.permission("tool.use", effect="deny"))
    settings["agents"]["ci"]["steps"] = 3
    structured_output.configure(settings, structured_output.REVIEW_SCHEMA)
    guidance = Path("AGENTS.md")
    prompt = run.prompt("review-snapshot")
    if guidance.is_file():
        with guidance.open() as stream:
            prompt += "\n\nTrusted repository guidance:\n" + stream.read(MAX_SOURCE_FILE)
    prompt += f"\n\n{structured_output.INSTRUCTIONS}\n\nPR data:\n{json.dumps(data)}"
    with tempfile.TemporaryDirectory() as profile:
        cwd = Path(profile) / "work"
        cwd.mkdir()
        env = run.session_env(profile, settings, name, base=("PATH", "LANG", "LC_ALL"))
        response = subprocess.run(
            ["opencode", "--standalone", "run", "--archived", "--format", "json", "--agent", "ci", "--model", name],
            cwd=cwd, env=env, input=prompt.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    try:
        events = io.StringIO(response.stdout.decode())
    except UnicodeDecodeError:
        raise ValueError("OpenCode response [invalid_event_stream]: output is not UTF-8") from None
    result = structured_output.result_from_events(events, allow_other_tools=False)
    response.check_returncode()
    return result


def publish(number, pr, directory):
    with (directory / "review-output" / "review-result.json").open("rb") as stream:
        raw = stream.read(MAX_RESULT + 1)
    run.check(len(raw) <= MAX_RESULT, "Oversized review result")
    payload = json.loads(raw)
    run.fields(payload, "run_id", "number", "snapshot", "result")
    expected = run.snapshot(pr)
    run.check(type(payload["number"]) is int and payload["number"] == number
              and payload["run_id"] == os.environ["GITHUB_RUN_ID"],
              "Review result does not match the requested run and PR")
    if payload["snapshot"] != list(expected):
        print("PR changed; discarding review.")
        return
    run.ensure_commit(expected[0])
    run.ensure_commit(expected[2])
    base = run.git("merge-base", expected[2], expected[0])
    marker = run.snapshot_marker(expected, base)
    if run.previous_review(number) == (marker, True):
        run.reconcile_reviews(number)
        return
    run.publish_review(number, pr, marker, payload["result"])


def output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        for key, value in values.items():
            print(f"{key}={value}", file=stream)


def main(stage):
    run.check(os.environ["GITHUB_EVENT_NAME"] == "workflow_run"
              and run.git("rev-parse", "HEAD") == os.environ["GITHUB_SHA"],
              "Snapshot review must run from the trusted workflow checkout")
    directory = Path(os.environ["RUNNER_TEMP"])
    if stage == "infer":
        payload = json.loads((directory / "review-input.json").read_text())
        run.fields(payload, "number", "snapshot", "data")
        result = infer(payload.pop("data"))
        (directory / "review-result.json").write_text(json.dumps(
            payload | {"run_id": os.environ["GITHUB_RUN_ID"], "result": result}))
        return
    target = request(json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()))
    if target is None:
        return
    number, head, branch, retargeted = target
    if stage == "reconcile":
        run.reconcile_reviews(number)
    pr = candidate(number, head, branch)
    if pr is None:
        return
    if stage == "reconcile":
        output(number=number, head=head, branch=branch)
    elif stage == "prepare":
        if prepare(number, pr, retargeted, directory):
            output(ready="true")
    else:
        run.check(stage == "publish", "Unknown snapshot review stage")
        publish(number, pr, directory)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except subprocess.CalledProcessError as error:
        sys.exit(f"Command failed with exit code {error.returncode}")
    except (ValueError, KeyError) as error:
        sys.exit(str(error))
