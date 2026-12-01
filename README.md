# ci

Shared GitHub Actions steps and workflows for ftes's repos. Pin them by commit, like any action
(`ftes/ci/setup@<sha> # v1.2.3`); Renovate's `github>ftes/renovate-config` preset opens one PR
per release and merges it once the repo's checks pass, so each repo's CI tests each release.

| | |
|---|---|
| [`setup`](setup/action.yml) | Erlang (precompiled) and Elixir with mise, deps and `_build` from the cache, deps compiled; fails if `deps.get` changes `mix.lock` (`mix.lock.oldest` on the oldest lane) |
| [`playwright-browser`](playwright-browser/action.yml) | the Playwright driver, a browser and its system packages, cached |
| [`claude`](claude/action.yml) | claude-code-action with the shared model, tool rules and no attribution, a safe step summary |
| [`claude-tag`](claude-tag/action.yml) | for `@claude`: skips other repositories' and Renovate's PRs, lists maintainers' comments and the allowed `gh` commands |
| [`claude-review`](claude-review/action.yml) | a PR review's increment since the last one, maintainers' comments and the prompt |
| [`opencode-auth`](opencode-auth/action.yml) | exchanges the job's GitHub OIDC token for a short-lived service-account `token`; needs `id-token: write` and the service account's `client-id`; pass the output as `OPENCODE_API_KEY` to the OpenCode step |
| [`opencode-install`](opencode-install/action.yml) | installs the pinned OpenCode V2 and Claude Code CLIs |
| [`opencode`](opencode/action.yml) | gates `/agent`, reconciles PR verdicts, and runs and publishes reviews and commands |
| [`opencode-nightly`](opencode-nightly/action.yml) | proposes one improvement and opens a checked PR ready for review |
| [`trusted-publication`](trusted-publication/action.yml) | exposes a Python API to publish a checked Git index as a create-only draft PR |
| [`review-threads`](review-threads/action.yml) | a PR's open findings by reviewer bots, for Claude to address; [`answer`](review-threads/answer/action.yml) replies, reacts and resolves the fixed ones |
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
  token's claims (Hex's workload identity, Claude's token exchange).
- **Flat.** An action here can't call another one at its own commit, so callers compose them.
- **Small.** A need of one repo is a step next to the shared one in that repo, not a new input.

## Model selection

Every OpenCode runner (`opencode`, `opencode-nightly`, `opencode-scheduled`) takes a `model`
input; pass the repository Actions variable `vars.OPENCODE_MODEL`. Empty means
`claude-agent/claude-opus-5-5`, which runs through the Claude Code subscription: pass the
`CLAUDE_CODE_OAUTH_TOKEN` secret as `claude-token`. To switch to OpenCode Go, set the variable to
`opencode-go/<model>` and set `OPENCODE_CLIENT_ID`. Always run `opencode-auth` with the same
`model` and pass its `token` as `model-token`; it skips the exchange for Claude models.
`opencode-scheduled` does that exchange itself: pass it `client-id` instead. `opencode-nightly`
stays on Claude, since its inference job holds no OIDC: it warns and uses the default for an
`opencode-go/` model. Other providers are
rejected, and so are padded values.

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

When `infer` reports `proposed == 'true'`, upload `$RUNNER_TEMP/proposal.json`. Start a
separate verification job only when that artifact exists. Use `cache-mode: none` and no model
credentials or OIDC. Pass `cache: 'false'` to `setup` and `playwright-browser` when using them
in that job. Download the proposal by artifact ID to `$RUNNER_TEMP/proposal`, then run
`normalize`. If it returns no tree, stop. Otherwise upload `$RUNNER_TEMP/normalized/proposal.json`
and run `verify` with the sealed tree.

Run `publish` only when verification succeeded and the sealed artifact exists. Give only this
fresh job `id-token: write`, and download the sealed artifact by ID to `$RUNNER_TEMP/normalized`.
A matching tree identifies the files; the job dependency establishes that the checks passed.
Inspect partial publication failures manually.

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
