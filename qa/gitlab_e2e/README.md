# Run original GitLab CE 19.6.2 examples

[gitlab-e2e](../../scripts/gitlab-e2e) runs the original GitLab FOSS QA scenarios
through `bundle exec ruby bin/qa`. It selects examples by their upstream RSpec IDs.
The [catalog](catalog.py) accounts for 368 declarations (93 API and 275 browser),
including examples that need services the lab cannot provide. Only an observed
test result counts as a pass.

## Choose a run

Start at the repository root. Inspect the matrix without installing Ruby, starting
servers or building Rust.

```sh
./scripts/gitlab-e2e --mode plan --target both --suite all --shard-count 12
```

On a disposable Linux host, choose one of these runs. The default is GitCrab
with all profiles. Use `both` to compare the same selection and seed on each server.

```sh
./scripts/gitlab-e2e --target gitcrab --suite smtp
./scripts/gitlab-e2e --target gitcrab --suite webhooks
./scripts/gitlab-e2e --target gitcrab --suite all
./scripts/gitlab-e2e --target gitlab --suite all
./scripts/gitlab-e2e --target both --suite all
./scripts/gitlab-e2e --target gitcrab --retry-failed
```

- `--suite api` and `--suite browser` filter by upstream category across profiles.
  `--suite orchestrated` selects everything outside `ordinary` and `pending`.
  Each profile name below also works as a suite.
- `--browser chrome` and `--seed 20261` are the defaults. Firefox uses
  `--browser firefox`. The scenario timeout defaults to 3600 seconds per attempt.
  Set `--timeout` between 1 and 7200 seconds.
- For `ordinary` only, the runner stops the QA process group if an example
  stays active for 300 seconds after its RSpec start event. That ID keeps
  its `timeout` result. Within the remaining scenario budget the runner
  continues only IDs that never started and have no result, using the same
  lab and seed. This stays part of the same attempt. An interrupted example
  may leave data behind and affect later examples in the lab.
- The CLI prints the report directory. Use `--output` to choose a new or empty
  directory outside the checkout. Local runs discard intermediate shard records.

## Prepare a disposable host

Use a non-root account in an isolated Linux x86_64 VM. CI uses Ubuntu 24.04.
The runner creates its own databases, accounts and synthetic projects. Do not
supply an existing server, database, production data or credentials.

- Install Bash, Git, Python 3.12, standard build tools, curl and OpenSSH.
  Preparation fetches the pinned QA checkout and installs its frozen gems.
  Preinstall Ruby 3.4.10 and Bundler 4.0.19 to avoid building Ruby locally.
- For local runs, put Chrome or Chromium and a matching ChromeDriver on `PATH`,
  or use Firefox and geckodriver with `--browser firefox`. The CLI uses the
  installed pair even for API selections.
- GitCrab needs the [server prerequisites](../../CONTRIBUTING.md) and PostgreSQL
  16 server tools on `PATH`. Local mode builds the locked `forge-server` binary
  once with two jobs unless `FORGE_BIN` points to an existing candidate.
- CE and service containers use the VM's local Docker daemon at
  `/var/run/docker.sock`. Allow image pulls during preparation. Webhooks need
  `libnss-wrapper`. CE metrics use loopback ports 8082 and 8083.

Budget one server, its database, a browser and any profile services per active
shard. Migration scenarios also start a separate CE source, so a CE migration
can have two CE containers running at once. Allow disk space for the Rust build,
QA gems and Docker images. Run one shard at a time per VM. Local mode does this
serially. Every target, shard and retry gets a fresh lab. Keep QA directories
private and separate between concurrent jobs. Dispose of the VM after the run.

### Browser setup and session checks

The pinned [GitLab QA Dockerfile](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/qa/Dockerfile#L2)
selects Chrome 138. Chrome 158 rejects the wildcard origin Capybara 3.40.0
uses to clear storage during [session reset](../native-qa.md#check-browser-session-cleanup).
For Chrome jobs, [CI setup](../prepare-gitlab-qa-browser.sh) downloads Chrome
for Testing and ChromeDriver 138.0.7204.183 into the runner's temporary
directory. It verifies both SHA-256 digests before extraction and checks both
versions. Use this pair only on isolated VMs with synthetic data.

Local mode and CI run the [browser check](../check-gitlab-qa-browser.sh)
before creating test accounts. Local Chrome runs prefer a `chrome` executable
beside ChromeDriver, then look for `google-chrome`, `chromium` or
`chromium-browser` on `PATH`. The browser and driver versions reported by
the Chrome session must both match the prepared driver's full version.
The check visits `about:blank` and resets Capybara for either browser. A
failed check blocks the shard. The check itself runs no examples. Keep
Firefox and Chrome results separate.

If invoking `--mode run` directly, check the prepared QA root first. Match
`QA_BROWSER` to the shard's `--browser` setting.

```sh
QA_BROWSER=chrome bash qa/check-gitlab-qa-browser.sh "$ROOT"
```

## Profiles and limits

| Profile | Examples | Lab requirements |
| --- | ---: | --- |
| `ordinary` | 296 | Whole spec files. Some examples require extra services or a special topology. |
| `pending` | 4 | Separate ordinary lab. RSpec determines the outcome. |
| `smtp` | 7 | Disposable MailHog. |
| `webhooks` | 10 | Disposable Smocker and local hostname resolution. |
| `migrations` | 15 | Separate CE import source and MailHog for the SMTP scenario. |
| `metrics` | 3 | Puma and Sidekiq metrics endpoints. |
| `service_ping_disabled` | 1 | Instance with Service Ping disabled. |
| `repository_storage` | 5 | Three examples need two Gitaly storages on CE. Two more require Praefect on both targets. |
| `gitaly` | 7 | Blocked by missing replica or mutual TLS configurations. |
| `registry`, `integrations`, `identity` | 7 + 5 + 3 | Blocked by missing registry, external integration or identity infrastructure. |
| `webide`, `pages`, `geo` | 3 + 1 + 1 | Require a trusted browser origin, Pages routing or EE Geo replication respectively. |

The `repository_storage` lab uses one disposable CE container with two local
Gitaly storages, `default` and `secondary`. Upstream QA reads the Gitaly log
with `docker exec gitlab`. Use a separate VM where no container, even a stopped
one, owns the name `gitlab`. The three examples cover project and snippet moves
and a fork after a move. GitCrab lacks the second storage and Gitaly log, so
these IDs report `blocked` with `missing_secondary_storage` on GitCrab.

The catalog blocks 69 examples on both targets, including those requiring GDK Cells, Praefect,
an instance runner or a Docker executor that mounts the host socket. Another
51 examples require a privileged runner. Only GitHub-hosted jobs on the
`main` branch of `git-rust/git-crab` may run those examples, on push, schedule
or manual dispatch. Local and pull request runs record them as blocked.

| Eligible examples in `all` | GitLab CE | GitCrab |
| --- | ---: | ---: |
| Local run | 248 | 245 |
| Trusted job on `main` | 299 | 296 |

These numbers describe the plan. Check actual starts in the report. The
blocked examples make the full selection incomplete.

## CI and replay

The [workflow](../../.github/workflows/gitlab-e2e.yml) selects GitCrab
`ordinary` for pull requests and pushes to `main`. The weekly schedule selects
`both` and `all`. Use manual dispatch on `main` to choose a narrower run.
CI builds the candidate once and checks its SHA-256 on download. Up to 12
shards run on separate hosts. A failing shard does not cancel its siblings.

For a complete set of artifacts, choose **Re-run all jobs** or start a new
`workflow_dispatch` with `retry_failed` enabled. The latter runs the selected
suite and retries its failures once within that run. **Re-run failed jobs**
can leave the report incomplete because successful shards do not upload new
artifacts. Keep each GitHub `run_attempt` separate, including during local
replay. Never fill gaps with artifacts from an earlier attempt.

`--shard-count` balances ordinary spec files across up to 96 shards per target
(default 1 locally, 12 in CI). Other profiles are grouped by scenario.
Blocked IDs get their own group. Use the one-based shard numbers in the plan.
For a single job, pass `--mode run`, one target, `--shard`, a prepared
`--root`, and an external `--output`. Provide `FORGE_BIN` for a prebuilt
GitCrab candidate. Use the same selection and runner context as the plan.

Each `result-*.json` contains `run`, `target`, `shard`, `seed`, `browser`,
`attempt` (1 or 2) and `records`. The `shard` number is a one-based integer.
The [reporter](report.py) checks each RSpec ID against the same shard plan
for GitLab and GitCrab. A missing number, an ID on the wrong shard or two
files for the same `(target, shard, attempt)` make the report incomplete.

If all examples finish but RSpec reports errors outside them,
the shard records `rspec_outside_examples` in `problems`. Lab cleanup failures
add `cleanup_failed` and teardown timeouts add `teardown_timeout`. The codes
can occur together, each at most once. The shard keeps completed results
and returns exit code 2 for any of these problems. Older reports used
`cleanup_failed` for both RSpec errors outside examples and lab cleanup
failures. Keep that code when replaying those reports.

If a completed RSpec summary reports exactly one error outside examples
and its source is unambiguous, the runner logs only the hook (`after_context`
or `after_suite`) and a fixed failure category to stderr. It omits the raw
message and leaves the report artifacts unchanged.

Each record has `id`, `status`, `started`, `duration` in seconds, `stage`
and `reason`. Keep raw logs, browser captures, exception text and
credentials out of artifacts.

The `run` object records the pinned GitLab FOSS commit in `reference`.
GitHub Actions also records `run_id`, `run_attempt` and `github_sha` from
`GITHUB_RUN_ID`, `GITHUB_RUN_ATTEMPT` and `GITHUB_SHA`. The report job checks
all three against its own environment. The workflow attempt covers all
shards, including both RSpec attempts when a failed example is retried.

Local mode generates a fresh `local_id` for the whole invocation. It makes no
commit claim for a prebuilt binary. To coordinate multiple manual `--mode run`
commands outside Actions, generate one ID with
`RUN_ID=$(python3 -c 'import uuid; print(uuid.uuid4().hex)')` and pass
`--local-run-id "$RUN_ID"` to each shard of that comparison. Use separate
output directories and generate a new ID for the next comparison.

## Replay a report offline

Unpack the shards of a single run and workflow attempt below `$INPUTS`.
The first valid receipt sets the expected `run` for offline replay. Other
identities, missing fields or a different reference invalidate the report.
Check `report.json` against the original run metadata. For receipts without
`run` or `shard`, replay with the reporter from the original commit SHA.

Match the original target, suite, seed, browser, shard count and retry setting.
Use the same checkout and runner context. Local report validation applies local
restrictions. For trusted runner results, use the report artifact produced
by the workflow.

```sh
OUT=$(mktemp -d)
./scripts/gitlab-e2e --mode report --inputs "$INPUTS" --output "$OUT" \
  --target both --suite all --browser chrome --seed 20261 --shard-count 12
```

## Read the report

`summary.md` supplies the job summary. Open `report.html` locally to search by
RSpec ID or title and filter by profile and first result. **GitLab passed,
GitCrab failed** selects first-attempt differences. The ranked reasons only
count those examples. All rows remain readable with JavaScript disabled.
`report.md` gives a static comparison. `report.json` includes all 368 IDs with per-target
attempts, comparisons, totals, reason counts and reconciliation problems.
It preserves `shard` for every valid attempt received, including retries.
Totals count the selected IDs only. `junit.xml` separates targets and attempts.
A separate `collection` suite records collection and teardown errors in
`system-err` and the error totals, with zero extra test cases.

| Status | Meaning |
| --- | --- |
| `passed`, `failed` | RSpec started the example and reported a result. |
| `pending`, `skipped` | Upstream reported a pending example or a skip. |
| `setup_error` | Preparation, hooks, result collection or cleanup failed. |
| `blocked` | The plan lacks a required service, profile or permitted runner. |
| `not_run` | No valid result, or the example or target was outside the selection. |
| `timeout` | The example or scenario reached its time limit. |

Read `started` separately. A failure in `before(:context)` or a declared skip
can produce RSpec events without executing the example. A dynamic skip can
occur after execution starts. A `browser_session` error counts as an
infrastructure problem even if GitLab passes. Compare first attempts before
attributing a failure to GitCrab. A diagnostic such as `feature_flag_404` requires an explicit
upstream marker. It does not by itself establish the cause. A `network_error`
after an example starts remains a test failure. Check service availability
and connectivity on both targets before attributing it to the server.

For a generic `exception`, the [runner](runner.py) may log the example ID,
an allowlisted exception class or `unknown`, and one upstream source location.
It checks the Ruby path against the pinned `qa/qa/` tree and the line number
against the file. The job log omits raw exception messages and backtraces.

With `--retry-failed`, only failed IDs get one retry. A subsequent pass marks
the example flaky and preserves the original failure. The report returns
`0` only when every selected example passed on every requested target,
`1` for complete runs with failures and `2` for incomplete or invalid evidence.
Missing, duplicate or unexpected results invalidate the run. An incomplete
selection takes precedence over failures.

## Reproduce the inventory

The [metadata run](https://github.com/git-rust/git-crab/actions/runs/52828432751)
checked the two upstream declaration digests. To repeat the check on a clean
checkout, prepare a private QA root outside the repository.

```sh
git submodule update --init --depth 1 -- tools/ce
ROOT=$(mktemp -d)
QA_BROWSER=chrome bash qa/prepare-gitlab-qa.sh "$ROOT"
python3 -B -m qa.gitlab_e2e.refresh_catalog --root "$ROOT" --check
```

[refresh_catalog.py](refresh_catalog.py) uses `--test-metadata-only` on GitLab
FOSS revision `1d622aeef067af01274e9569ac3760c8c15c7e1d`. It checks both
[metadata hashes](../../tests/fixtures/ce-19.6.2/ce-qa-19.6.2.json) and all
[368 pinned IDs](../../tests/fixtures/ce-19.6.2/ce-19.6.2-contract-ids.json).
Omit `--check` to regenerate [declarations.json](declarations.json) after
validation. It stores only `id`, `full_description`, `line` and `declared_tags`
in ID order. Metadata collection executes zero examples.

## Add a profile

1. Read the upstream spec and its scenario in `qa/qa/scenario/test/`.
   Map existing IDs, services and the original scenario in [catalog.py](catalog.py).
   Keep a specific blocker for every unmet prerequisite.
2. Add disposable resources and teardown to [services.py](services.py) and
   [lab.py](lab.py). Test failed setup, cleanup and retry isolation for both targets.
3. Register the profile and image preparation in [cli.py](cli.py) and update
   the workflow choices. Test selection, blocked reasons, whole-file sharding,
   result validation and the pinned inventory.
4. Run the offline tests below, inspect the plan, then run the profile against
   both targets. Check actual starts and compare original results before
   reporting compatibility.

```sh
python3 -B -m unittest discover -s qa/gitlab_e2e -t .
python3 -B qa/test-gitlab-e2e-workflow.py
```

The workflow test needs PyYAML. Keep the upstream examples and assertions unchanged.
