# Replay the native GitLab QA slice

The [native CE QA workflow](../.github/workflows/native-ce.yml) runs only on manual dispatch against `main`. A maintainer can start it after reviewing the candidate.

```sh
gh workflow run native-ce.yml --repo git-rust/git-crab --ref main
```

Check the job's commit ID before using the results. The workflow builds `forge-server` from the checked-out revision. It uses a fresh GitHub-hosted Ubuntu 24.04 runner with PostgreSQL 16, Docker Compose and Git. It accepts no address, account or credential inputs.

The optional `browser` input defaults to `chrome`. For an independent Firefox run, use the same command with `-f browser=firefox`. Both jobs pass the same [browser selection](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/qa/qa/runtime/env.rb#L250-252) to the headless reset check and to QA on both servers. The runner must already have Chrome with ChromeDriver or Firefox with geckodriver. Preparation reports their versions and fails if the selected pair is unavailable. Chrome keeps Selenium Manager in offline mode with ChromeDriver on `PATH`. Firefox uses an explicit path to the local geckodriver. Both profiles set `SE_OFFLINE=true` and never switch browsers on failure.

Keep the results for each browser separate. The native summary, `qa.candidate` log entry and design results record `browser`. A successful Firefox run gives no evidence for Chrome.

The [preparation script](prepare-ce-qa.sh) fetches the pinned FOSS revision and the checked-in CE helper submodule. It checks Ruby 3.4.10 against the upstream version file and Bundler 4.0.19 against the QA lockfile before downloading Ruby. It verifies the official Ruby archive against a pinned SHA-256 digest and freezes QA dependencies. REST validation uses `json_schemer` 2.4.0. All client downloads finish before the [isolated lab](ce_lab.py) starts. The separate `design` preparation mode creates `$RUNNER_TEMP/paired-design` with that source tree, Ruby, gems and GraphQL.js 16.11.0. The [design job](ce-design-qa.md) uses that Ruby installation on its own runner. Each job has a separate CE instance.

The job captures dry runs and verifies the metadata for all 368 pinned declarations. It then uses the existing [candidate checks](../tests/compat/replacement_report.py) to run stock `bin/qa` with seed 20261 and compare 14 REST schemas on each side. Expect two API examples, one login, one issue creation, two issue changes, two repository clones and one merge request creation. The CE client uses an ordinary disposable account. The local candidate starts after CE cleanup. Each side has a separate source worktree and private output directory.

The hosted job creates a fresh public sandbox inside each disposable loopback instance. The API, clone and merge request examples use the [stock project factory](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/qa/qa/resource/project.rb#L36-40), which creates a [public subgroup](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/qa/qa/resource/group.rb#L28-34). Both servers reject that subgroup under a private parent. The sandbox holds synthetic fixtures only. The job checks the loopback origin before creating the group and leaves existing groups unchanged.

After validating the results, the job logs a `qa.candidate` line before
the totals, even when some cases failed. It identifies the GitCrab and CE
revisions, executable SHA-256, run ID and attempt (`123a2` means run 123,
attempt 2), round and count of QA examples passed on both sides.

Review the job summary for per-ID outcomes, declaration selection, evidence hashes, candidate revision and executable digest. The remaining QA list is sorted. Both sides must pass each selected ID. A failure, pending result, skip or missing evidence blocks the job. Raw logs, credentials, screenshots and reports stay in temporary private storage. This is a fresh round A. It provides no evidence about restored instances, round B or examples outside the selection.

For the login, issue and merge request browser examples, a failed case
also emits a `qa.failure` line. The one-based example number follows the
suite selection order. The [same observer as design QA](ce-design-qa.md)
identifies the first failure if a cleanup hook also failed. The step,
kind, source and frame fields use fixed categories. A `sign-in` step
identifies the call to the login flow, which includes starting the
browser and checking the page. It cannot establish why that call failed.
The original RSpec report and paired checks still determine coverage.
Repository clone uses Git directly and has no login diagnostic.

Run the guards offline without a server or Ruby installation.

```sh
python3 -B tests/compat/test_qa_report.py
python3 -B deploy/test-ce-native-qa.py
bash -n deploy/prepare-ce-qa.sh
bash -n deploy/check-ce-qa-browser.sh
```

## Check browser session cleanup

Before creating any accounts or starting either server, both jobs
[open a disposable browser session](ce_qa_browser.rb) using the pinned QA
browser configuration. Visiting `about:blank` makes the session active
so that Capybara actually runs `reset!`. The probe checks the selected
driver and the browser name returned by the WebDriver session before reset.
The [launcher](check-ce-qa-browser.sh)
uses a temporary home, the selected local driver and a 90-second timeout.
It discards the child process output.

The fixed result is `passed`, `invalid-argument`, `timeout` or `failed`.
Only a completed reset with a clean process exit passes. The
`invalid-argument` result identifies Selenium's invalid argument exception
during reset. [Capybara 3.40.0](https://github.com/teamcapybara/capybara/blob/3.40.0/lib/capybara/selenium/driver_specializations/chrome_driver.rb#L36-L55)
sends a wildcard origin when clearing storage.
[Chrome 158](https://github.com/chromium/chromium/blob/158.0.8127.88/content/browser/devtools/protocol/storage_handler.cc#L626-L667)
rejects this input. See the [upstream reproduction](https://github.com/teamcapybara/capybara/issues/2865).
The diagnostic alone cannot identify why an individual RSpec example failed.

A failed reset fails the job. The original QA and API checks still run
to preserve independent evidence, including REST results. A failed setup,
skipped probe or cancellation blocks the profile. The probe earns no QA credit.
