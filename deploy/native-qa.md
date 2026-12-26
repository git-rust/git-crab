# Replay the native GitLab QA slice

The [native CE QA workflow](../.github/workflows/native-ce.yml) runs only on manual dispatch against `main`. A maintainer can start it after reviewing the candidate.

```sh
gh workflow run native-ce.yml --repo git-rust/git-crab --ref main
```

Check the job's commit ID before using the results. The workflow builds `forge-server` from the checked-out revision. It uses a fresh GitHub-hosted Ubuntu 24.04 runner with PostgreSQL 16, Docker Compose, Git, Chrome and a matching ChromeDriver. It accepts no address, account or credential inputs.

The [preparation script](prepare-ce-qa.sh) fetches the pinned FOSS revision and the checked-in CE helper submodule. It selects Ruby from the upstream version file, verifies the Ruby archive against the official release index, installs the Bundler version from the QA or root lockfile and freezes QA dependencies. If neither lockfile specifies Bundler it uses the one shipped with that Ruby. REST validation uses `json_schemer` 2.4.0. All client downloads finish before the [isolated lab](ce_lab.py) starts. The separate `design` preparation mode creates `$RUNNER_TEMP/paired-design` with that source tree, Ruby, gems and GraphQL.js 16.11.0. A separate design job can put `$RUNNER_TEMP/paired-design/ruby/bin` first on its PATH.

The job captures dry runs and verifies the metadata for all 368 pinned declarations. It then uses the existing [candidate checks](../tests/compat/replacement_report.py) to run stock `bin/qa` with seed 20261 and compare 14 REST schemas on each side. Expect two API examples, one login, one issue creation, two issue changes, two repository clones and one merge request creation. The CE client uses an ordinary disposable account. The local candidate starts after CE cleanup. Each side has a separate source worktree and private output directory.

Review the job summary for per-ID outcomes, declaration selection, evidence hashes, candidate revision and executable digest. The remaining QA list is sorted. Both sides must pass each selected ID. A failure, pending result, skip or missing evidence blocks the job. Raw logs, credentials, screenshots and reports stay in temporary private storage. This is a fresh round A. It provides no evidence about restored instances, round B or examples outside the selection.

Run the guards offline without a server or Ruby installation.

```sh
python3 -B tests/compat/test_qa_report.py
python3 -B deploy/test-ce-native-qa.py
bash -n deploy/prepare-ce-qa.sh
```
