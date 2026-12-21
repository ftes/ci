# ci

Shared GitHub Actions steps and workflows for ftes's repos. Pin them by commit, like any action
(`ftes/ci/setup@<sha> # v1.2.3`); Renovate's `github>ftes/renovate-config` preset opens one PR
per release and merges it once the repo's checks pass, so each repo's CI tests each release.

| | |
|---|---|
| [`setup`](setup/action.yml) | Erlang (precompiled) and Elixir with mise, deps and `_build` from the cache, deps compiled; fails if `deps.get` changes `mix.lock` (`mix.lock.oldest` on the oldest lane) |
| [`playwright-browser`](playwright-browser/action.yml) | the Playwright driver, a browser and its system packages, cached |
| [`opencode-auth`](opencode-auth/action.yml) | for `opencode-go/` models, exchanges the job's GitHub OIDC token for a short-lived service-account `token`; needs `id-token: write`, the service account's `client-id` and `model`; pass the output as `model-token` |
| [`opencode-install`](opencode-install/action.yml) | installs the pinned OpenCode V2 and Claude Code CLIs |
| [`opencode`](opencode/action.yml) | gates `/agent`, reconciles PR verdicts, and runs and publishes reviews and commands |
| [`opencode-nightly`](opencode-nightly/action.yml) | proposes one improvement and opens a checked PR ready for review |
| [`trusted-publication`](trusted-publication/action.yml) | exposes a Python API to publish a checked Git index as a create-only draft PR |
| [`kamal-deploy`](kamal-deploy/action.yml) | Ruby and Kamal with mise, SSH with pinned host keys, `kamal deploy` |
| [`elixir-image.yml`](.github/workflows/elixir-image.yml) | reusable: keeps the Dockerfile's hexpm/elixir image on the repo's toolchain |
| [`usage-rules-sync.yml`](.github/workflows/usage-rules-sync.yml) | reusable: commits `mix usage_rules.sync` to Renovate's PRs |
| [`release.exs`](release/release.exs) | a library's release, run locally from a checkout of main: `release/release.exs fluffy 0.9.0` |

Each file's header shows how to call it.

## Rules

- **Mechanics only.** No hostnames, IPs, secret names or anything else about one environment:
  those stay in the repo that uses them, and this repo stays public.
- **Steps, not jobs.** Triggers, services, matrices, permissions, secrets and the required check
  stay in each repo's workflow, where they can be read and audited. A reusable workflow is only
  for a job that is the same everywhere, and none touches OIDC: a reusable workflow changes the
  token's claims (Hex's workload identity, OpenCode's token exchange).
- **Flat.** An action here can't call another one at its own commit, so callers compose them.
- **Small.** A need of one repo is a step next to the shared one in that repo, not a new input.

## Model selection

Every model session takes the repository Actions variable `vars.OPENCODE_MODEL` as `model`. Empty
means `claude-agent/claude-opus-5-5` through the Claude Code subscription: pass the
`CLAUDE_CODE_OAUTH_TOKEN` secret as `claude-token`. `opencode-go/<model>` switches to OpenCode Go,
which needs a short-lived token from OIDC: run `opencode-auth` with `client-id:
vars.OPENCODE_CLIENT_ID` and the same `model`, and pass its `token` as `model-token`; it skips the
exchange for Claude models. Other providers and padded values are rejected.

Only jobs that already hold OIDC switch providers: review and commands, which publish through the
OpenCode App. A model job without OIDC, such as `opencode-nightly` inference, stays on Claude: for
an `opencode-go/` model it warns and uses the default. Repos follow the same rule in their own
model scripts.

Automatic reviews that only need the PR diff and bounded changed source can use
[`opencode-review`](opencode-review/action.yml). Keep the credential-free PR signal in
`.github/workflows/opencode-review.yml`; a default-branch `workflow_run` workflow checks out
`github.sha` with full history and composes `reconcile`, `prepare`, `infer`, and `publish`.
Keep repo-specific eligibility checks in the caller after reconciliation. Pass the Claude
credential only to inference and give App OIDC only to reconciliation and publication.
Upload `$RUNNER_TEMP/review-result.json` from inference and download it by artifact ID to
`$RUNNER_TEMP/review-output` in the fresh publishing job.

## Interactive OpenCode

Keep event filters, job permissions, concurrency and toolchain setup in the caller. Install the
OpenCode GitHub App on the repository for publishing. Ignore `tmp/opencode/`, where the runner
saves context.

- PR review: check out with full history and `persist-credentials: false`, run `opencode` with
  `mode: reconcile-reviews`, and switch to the PR head before local setup. Install the CLIs, then
  use `mode: review` with the model credentials.
- Command: run `mode: gate` before checkout or OIDC. Handle the `fork` output in a reply job.
  When `run` is `true`, check out the default branch with full history and no persisted
  credentials. Switch to the authorized `branch` (a remote branch for PRs, a new branch for
  issues), run local setup and install the CLIs. Use `mode: command` with `branch` and the model
  credentials; it rechecks authorization before running.

Pass repo-specific prompt text in `guidance`. The shared runner limits OpenCode to read tools
(plus file edits for commands) and publishes validated results through a separate App OIDC
exchange. The model gets neither the App token nor the GitHub job token.

## Nightly improvements

Serialize runs with workflow-level concurrency. Run `select` and `infer` in one read-only
job. Run `infer` only when `select` reports `eligible == 'true'`, passing the Claude
subscription credential only to `infer` and `repair`. Check out the trusted base in every job with
`persist-credentials: false`.

To remember skips, grant `actions: read` to the initial inference job and pass these
inputs to its `select` step:

```yaml
phase: select
focus: request-timeouts
skip-history: "true"
focus-paths: lib/request.ex test/request_test.exs
```

Choose the rotation, lowercase focus slug, paths and review criteria in the caller.
On repair, reuse the focus and omit `skip-history`. The editor gets `focus_paths`,
`last_skip_for_focus` (a commit SHA) and `changed_paths_since_skip` (up to 4,000
characters of `git diff --name-only`) as data. `skip_diff_status` is `complete`
(possibly empty), `truncated` or `unavailable` (for example, when the last skip
is outside the checkout).

Use space-separated repository-relative paths such as `.github/workflows/` or
`test/request*`. Each component accepts ASCII letters, digits, `_`, `-`, `.`
and Git's `*` wildcard; `.` and `..` components are invalid. Paths scope only
the diff. Omitting them covers the whole repository.

After a successful `infer` with no edits, the action uploads a `nightly-skip-<focus>`
marker for 14 days. Selection uses only artifact metadata from the last 30 runs of
this workflow on the default branch. Lookup and upload are best effort.

Set `manage-artifacts: 'true'` on `infer`, `repair`, `normalize`, and `verify` to share
the artifact handoff and single-repair checks. Start verification in a fresh job only
when inference returns an `artifact-id`. Use `cache-mode: none` and no model credentials or
OIDC. Pass `cache: 'false'` to `setup` and `playwright-browser` when using them in that job.
Pass the proposal ID to `normalize` as `artifact-id`. It outputs the formatted tree and the
ID of the sealed artifact. If there is no tree, skip verification. After any repo-specific test
setup, pass the sealed tree and artifact ID to `verify`.

Use `capture-diagnostic: 'true'` in the first verification job only. It returns either
`verified-artifact` or, for a failed check with a bounded diagnostic, `failed-artifact` and
`diagnostic`. Other failures stop the job. Run `repair` in a fresh inference job only for
that failed artifact. Pass the original focus to `select` and its `eligible` output, the failed
artifact ID, and the diagnostic to `repair`. Invoke `repair` even if `select` reports ineligible:
the action fails the job without running the editor. A repair that produces no proposal also fails.

Normalize and check a repair in a fresh job with the same setup as first verification.
Pass the first check's tree as `rejected-tree` to `normalize`; an empty or identical repair fails
before sealing. Run `verify` without diagnostic capture, so failure cannot start another repair.
The caller enforces the one-attempt limit by wiring only the first verification job to `repair`.

In managed workflows, expose `steps.check.outputs.verified-artifact` as an output of the
verification job. Run `publish` only when a successful verification or recheck job has a
nonempty `verified-artifact`. Use that artifact's ID and the normalized tree from the same
job. A diagnosed failure can leave the verification job green and its sealed artifact
available; neither authorizes publication. `failed-artifact` is only for repair.

Give only the fresh publishing job `id-token: write`, and download the selected artifact by
ID to `$RUNNER_TEMP/normalized`. Inspect partial publication failures manually.

Callers that manage artifacts themselves can omit `manage-artifacts` and continue to download
and upload the proposal files explicitly. Publish only when the check step itself succeeded,
even if the job used `continue-on-error` to capture a repair diagnostic. Another kind of nightly task states itself in
its prompt file (`instructions: prompt`) and sets its own
`branch-prefix`, `title` and, if its jobs replace the `verify` phase, `verification` and `commit-body`.
`data-file` and `reference-dir` give the model untrusted task data and untracked files to read;
`moved-base: follow` publishes on a moved default branch that left the proposal's files unchanged.
Pass the same values in every phase. A replacement for `verify` takes the normalized proposal
and returns a JSON string of at most 8 KB as `repair`'s diagnostic.

## Pull request CI

Triggers and job conditions can't be shared as an action, so the CI of each repo that uses these
copies the lines below. Any base branch runs, so stacked PRs get CI; drafts, and PRs below the top
of a GitHub stack (`gh stack link`; a `--base` chain alone isn't one, and each of its PRs runs CI),
skip their jobs: the top holds every change below it. A required check that aggregates jobs
(`needs:` with `if: always()`) puts the condition on its step instead, so those PRs report it green.

```yaml
on:
  push:
    branches: [main]
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]

concurrency:
  group: ${{ github.workflow }}-${{ github.event_name == 'pull_request' && github.ref || github.run_id }}
  cancel-in-progress: true

jobs:
  test:
    if: ${{ !github.event.pull_request.draft && (github.event.pull_request.stack == null || github.event.pull_request.stack.position == github.event.pull_request.stack.size) }}
```

So the top's CI vouches for the whole stack: merge it bottom-up (each merge's push to main runs CI
again), keep the top ready rather than a draft, and re-run CI on a PR that becomes the top when
the one above it closes, since no event starts a run for it.

An app that deploys main's head keeps its push runs in one group instead (`github.ref` for `push`
too, `cancel-in-progress` on PRs only), so pushes in between are dropped.

Each push to main that changes more than docs is tagged as the next patch release (`tag.yml`);
tag a minor or major by hand.
