# Replay the native GitLab QA slice

The [native CE QA workflow](../.github/workflows/native-ce.yml) runs only on manual dispatch against `main`. A maintainer can start it after reviewing the candidate.

```sh
gh workflow run native-ce.yml --repo git-rust/git-crab --ref main
```

Check the job's commit ID before using the results. The workflow builds `forge-server` from the checked-out revision. It uses a fresh GitHub-hosted Ubuntu 24.04 runner with PostgreSQL 16, Docker Compose, Git, Chrome and a matching ChromeDriver. It accepts no address, account or credential inputs.

The [preparation script](prepare-ce-qa.sh) fetches the pinned FOSS revision and the checked-in CE helper submodule. It checks Ruby 3.4.10 against the upstream version file and Bundler 4.0.19 against the QA lockfile before downloading Ruby. It verifies the official Ruby archive against a pinned SHA-256 digest and freezes QA dependencies. REST validation uses `json_schemer` 2.4.0. All client downloads finish before the [isolated lab](ce_lab.py) starts. The separate `design` preparation mode creates `$RUNNER_TEMP/paired-design` with that source tree, Ruby, gems and GraphQL.js 16.11.0. The [design job](ce-design-qa.md) uses that Ruby installation on its own runner. Each job has a separate CE instance.

The job captures dry runs and verifies the metadata for all 368 pinned declarations. It then uses the existing [candidate checks](../tests/compat/replacement_report.py) to run stock `bin/qa` with seed 20261 and compare 14 REST schemas on each side. Expect two API examples, one login, one issue creation, two issue changes, two repository clones and one merge request creation. The CE client uses an ordinary disposable account. The local candidate starts after CE cleanup. Each side has a separate source worktree and private output directory.

The hosted job creates a fresh public sandbox inside each disposable loopback instance. The API, clone and merge request examples use the [stock project factory](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/qa/qa/resource/project.rb#L36-40), which creates a [public subgroup](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/qa/qa/resource/group.rb#L28-34). Both servers reject that subgroup under a private parent. The sandbox holds synthetic fixtures only. The job checks the loopback origin before creating the group and leaves existing groups unchanged.

Review the job summary for per-ID outcomes, declaration selection, evidence hashes, candidate revision and executable digest. The remaining QA list is sorted. Both sides must pass each selected ID. A failure, pending result, skip or missing evidence blocks the job. Raw logs, credentials, screenshots and reports stay in temporary private storage. This is a fresh round A. It provides no evidence about restored instances, round B or examples outside the selection.

Run the guards offline without a server or Ruby installation.

```sh
python3 -B tests/compat/test_qa_report.py
python3 -B deploy/test-ce-native-qa.py
bash -n deploy/prepare-ce-qa.sh
```
