# CE replacement rehearsal for alpha.4

**Decision for the full scope on 26 December 2026 — NO-GO.** Both direct database swaps failed before the first replay request. Neither conversion nor rollback has paired evidence for this candidate. Keep the existing CE installation and its storage intact. This decision covers migration readiness only.

## Scope for the next run

**The two-way run is blocked.** The original GitCrab candidate
[eda33c9](https://github.com/git-rust/git-crab/commit/eda33c9f21818e3fee254a71198eeadeddec878e)
included [migration 339](https://github.com/git-rust/git-crab/blob/eda33c9f21818e3fee254a71198eeadeddec878e/migrations/0339_badges.sql).
Its [reverse converter](https://github.com/git-rust/git-crab/blob/eda33c9f21818e3fee254a71198eeadeddec878e/tools/e8/reverse/schema.sh#L4-L9)
stops at 301. The [preflight on `6e9a2127`](https://github.com/git-rust/git-crab/blob/6e9a2127f0b79fab8bbcc6f40ce2c1a4493878a9/tools/e8/reverse/schema.sh#L2-L20)
rejects both the original candidate and `6e9a2127` itself (migration 382).

Before round A, verify that the reverse converter supports the candidate's
migration history and populated tables. Pin one eligible GitCrab build on
Linux x86_64 and [GitLab FOSS CE 19.6.2](upstream.md) at `1d622aeef067af01274e9569ac3760c8c15c7e1d`.
From the GitCrab root, run `git submodule update --init -- tools/ce`.
Before measuring, verify that `git -C tools/ce rev-parse HEAD` matches
the benchmark commit pinned by `git rev-parse HEAD:tools/ce`.
Record the GitCrab commit, benchmark commit,
CE version, binary digest, client versions, enabled services, host limits and
fixture manifest. Repeat both rounds if the build changes.

The [scenario plan](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tools/e8/exchange.md#scenario-assignments-on-27-december-2026)
assigns 601 of 4,001 required IDs. The other 3,400 IDs lack a scenario.
The 21 capability gaps are separate. [Workload v1](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tools/e8/capacity-v1.json)
specifies 15 operations, 42 warm-up samples and 740 timed samples per side
in each round. These are planned counts. Matched capacity remains unmeasured.

- Use the four synthetic projects per side in the [two-way exchange](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tools/e8/exchange.md). Keep independent PostgreSQL clusters, Git storage, LFS, uploads, CI artifacts, package storage, registry data and encryption keys. Record project, ref, object and file counts and byte totals at the same frozen checkpoint. Production data and production credentials are excluded.
- Run Git over HTTPS and SSH, REST, GraphQL, upstream QA, Chromium, Runner, artifact and package clients, private Registry reads and writes, and the isolated callback receiver. Keep the [full inventory](../tests/fixtures/ce-19.6.2/) in scope, including contracts without a client. No narrower pilot is approved.
- Require zero missing objects, lost acknowledgements, unexpected grants, duplicate deliveries, failed samples or unexplained contract differences. Apply the [per-operation resource checks](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tools/e8/exchange.md#interpret-the-verdict) independently in both rounds. Record the first verified client read and write for each transfer and rollback. Each continuous window through verified write recovery must be at most 600,000 ms.
- Before a replay, prove both original stores are isolated and independently restorable. Verify opposite origins, protected reads, deletes, IDs, digests and queue receipts on each target. Evaluate direct boot and conversion separately. Rehearse rollback before writes, after a confirmed write and after a lost response. Preserve the original snapshots through both replays.

## Evidence available before the run

The [direct exchange baseline](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tests/compat/db_swap/compat_report.md) tested `58ccee643db4f43a16f5182710dc3d08058a76d7`. Its binary and reference image digests are recorded there. It cannot certify the newer candidate.

| Baseline observation | Result | Consequence |
| --- | --- | --- |
| Clean CE fixture | 126 passed, 1 failed, 0 skipped | Investigate the failed reference assertion |
| Clean GitCrab fixture | 124 passed, 3 failed, 0 skipped | Keep failing cases in the next run |
| Paired clean observations | 89 matched, 38 differed | Passing side-specific checks can still hide differences |
| Direct CE to GitCrab | Startup failed after [creating `_sqlx_migrations` on the CE copy](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tests/compat/db_swap/compat_report.md#database-copies) | [#256](https://github.com/git-rust/git-crab/pull/256) later added a project ID check before SQLx runs |
| Direct GitCrab to CE | Startup failed | CE could not load its settings |
| After direct exchange | 0 of 118 planned replay cases ran per side | All replay results remain blocked |
| Candidate conversion, rollback and downtime | Missing | No switchover decision can rely on these results |

The [five-fix comparison](https://github.com/git-rust/git-crab/pull/259) recorded 93 of 127 matching observations on a separate integration build. Its fresh web latency samples exclude the database and auxiliary services from the process memory measurements. They cannot establish matched single-node capacity or post-conversion performance.

## Isolated checks on separate builds

These synthetic checks used different GitCrab builds and independent data. They cannot be combined into a two-way rehearsal for `eda33c9` or any later candidate.

### Crash rollback to CE

The [rollback workflow on `6d0cd35`](https://github.com/git-rust/git-crab/blob/6d0cd356056f20e4e79a0377d814df774adb596a/.github/workflows/rollback-ce.yml) ran one exact test per fresh CE 19.6.2 instance. Both jobs verified cleanup. The pre-write interval measures the return to CE before allowing writes on GitCrab. The freeze interval measures the return to verified CE after writes. The full scenario includes setup and cleanup.

| [Run 51943328391](https://github.com/git-rust/git-crab/actions/runs/51943328391) | Passed | Failed | Skipped | Lost logical writes | Pre-write rollback (ms) | Freeze to verified CE (ms) | Full scenario (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Baseline](https://github.com/git-rust/git-crab/actions/runs/51943328391/job/160598651492) | 1 | 0 | 0 | 0 | 1038 | 6856 | 319564 |
| [Two projects](https://github.com/git-rust/git-crab/actions/runs/51943328391/job/160598651763) | 1 | 0 | 0 | 0 | 960 | 8552 | 288635 |

The [two-project replay](https://github.com/git-rust/git-crab/issues/38) reconciled 16 ordered effects. The second pass required zero writes. The timings apply only to these fixtures. Time to the first verified write in round B remains unmeasured.

| Scenario | Rollback evidence SHA-256 |
| --- | --- |
| Baseline | `2f87f5b61bd6209c05e0f4108133bc21722bcfb337140b9996ffd0e4b0ded70c` |
| Two projects | `ee30975922ea54b196f13a098306eaa9ea9549026409d7b5db83b956b6f4d163` |

### Registry restore

The [Registry job](https://github.com/git-rust/git-crab/actions/runs/51957416429/job/160642793538) on [`23ff282`](https://github.com/git-rust/git-crab/blob/23ff282aa06f5ac7caffa43f1cd52d5cd5307baf/.github/workflows/registry-restore.yml) used Skopeo and the pinned GitLab Registry v4.43.0-gitlab on loopback. Both the filesystem restore and the independent native restore passed from freeze `51957416429-1`. Checks covered TLS, token scope, pulls by tag and digest, layer contents, a Developer push and persistence of the first probe tag.

All seven negative controls passed. They rejected enabled cleanup, the wrong blob store, a missing shared layer despite a successful tag list, a Reporter push and pulls by anonymous, outsider and revoked clients. Cleanup stayed paused. The [fixture](https://github.com/git-rust/git-crab/issues/35) used synthetic metadata and filesystem blobs. A production Registry database or external bucket still needs a matching snapshot and reconciliation.

- GitCrab binary SHA-256 `1a93249ac95beac54ec2799bbd098194fbe2b7838c9f0c1da528cbce7ed1b840`
- Registry capture SHA-256 `abfb371b689adbbf6a189f24ebf34e6d87f806f80ef069851644351d176b109e`

### Paired Git LFS over HTTP

The [`ce.paired_lfs` job](https://github.com/git-rust/git-crab/actions/runs/51948675924/job/160615388220) on [`60b96cc`](https://github.com/git-rust/git-crab/blob/60b96cc19909c5b8a53cdb28b79bb7ab19dc4c91/.github/workflows/paired-ce.yml) passed its only comparison stage. The lab verified cleanup and reported zero skipped stages. With `git-lfs/3.8.1`, the same seeded scenario passed once on CE 19.6.2 and once on GitCrab. The [client](https://github.com/git-rust/git-crab/blob/60b96cc19909c5b8a53cdb28b79bb7ab19dc4c91/tests/compat/paired_lfs.py) compared private object transfers, digest rejection, role changes, locks and revoked access. This result covers only that job. SSH authentication, replay after migration and the other matrix profiles are outside its scope.

- GitCrab binary SHA-256 `7f45a927b86b1521f23b22e87b5c09be815a4f9719618c5855ff33f1fe96ebde`

### Imports from CE 19.6.2

Three isolated jobs ran GitCrab at `bbaddf3c880a3087f082bf3217b101a2fb2dcbe7` with binary SHA-256 `0f2f20dfad1d991d0a27948ab1005e8af142944052714fa582d57acf71bdda18`. Each job used its own disposable data.

| Job | Verified scope | Remaining limit |
| --- | --- | --- |
| [Import and restore](https://github.com/git-rust/git-crab/actions/runs/51961224248/job/160654730783) | Two confidential issues sharing a project-local IID across two projects, internal notes, manual closure, account access and one Generic file | Fork reviews and commit-driven closure need separate evidence |
| [Tag history](https://github.com/git-rust/git-crab/actions/runs/51961227313/job/160654740809) | One completed tag pipeline and job with trace and archive. Two replays produced zero new jobs or deliveries | One artifact metadata entry was skipped. No real Runner executed a fresh push |
| [Project files](https://github.com/git-rust/git-crab/actions/runs/51961230726/job/160654751406) | Six objects totaling 965 bytes, two npm versions and tags, rename, revoked access, missing tarball and key, two replays and two local deletions | One private project in a bounded capture window |

### Follow-up runs on 26 December

The three jobs below used separate builds and disposable stores. They leave the full-scope decision at **NO-GO**.

| Job and build | Result | What remains open |
| --- | --- | --- |
| [Issue import and restore](https://github.com/git-rust/git-crab/actions/runs/52003688022/job/160789628569) · `a3e24f3a` | All seven target checks passed. The two projects retained two issues, two internal notes, two manual closures, both label and milestone links and one Generic file. | CE alone supplied the two versions of a closed MR after a force push and branch deletion. Its history was excluded from import and restore. [#31](https://github.com/git-rust/git-crab/issues/31) |
| [CI history](https://github.com/git-rust/git-crab/actions/runs/51999307278/job/160775520060) · `15c89158` | One completed tag pipeline, one job, an archive and a trace survived conversion and restore. Two replays added zero jobs and zero deliveries. | One metadata entry was skipped. The job did not verify JUnit report bytes. [#32](https://github.com/git-rust/git-crab/issues/32) |
| [Runner](https://github.com/git-rust/git-crab/actions/runs/52000831915/job/160780483062) · `f72a823f` | Failed after the CE tag checkpoint and before the first push job checkpoint. | No completed push, artifact transfer or delivery can be credited to this run. The job did not identify the failing step. [#40](https://github.com/git-rust/git-crab/issues/40) |

The successful jobs recorded these GitCrab binary SHA-256 digests.

- `a3e24f3a` — `3bd4be0210d6f6569db64fe79979c7db04b4e428a65d04d7a9b6fb18e7985530`
- `15c89158` — `2465c721cb2b0dc3a689030949739fd311b5288ced06b73a6319f9e7c340ecf1`

### Desktop and mobile comparison

The [26 December browser run](https://github.com/git-rust/git-crab/actions/runs/52014322210/job/160823730618)
compared CE 19.6.2 with GitCrab [ccfa51cc](https://github.com/git-rust/git-crab/commit/ccfa51cc959fc0e7152985af9d368c5df261e6c4).
All eight navigation checks matched. Both viewports reached the same source file,
issue drawer, merge request and repository tree, including the sign-out check.
The visual check failed. None of the 26 screenshot pairs matched exactly.

The CE issue page failed its own shell check at both sizes. Verify the reference
page before attributing those two differences to GitCrab. The other 24 pairs
rendered on both sides. These selected pages show the percentage of pixels
where at least one RGB channel differed by more than 16.

| Page | 1440 × 900 | 390 × 844 |
| --- | ---: | ---: |
| Profile | 5.837% | 15.221% |
| Project overview | 1.451% | 8.821% |
| README | 2.419% | 5.264% |
| Merge request | 1.695% | 0.848% |

The mobile profile had the largest difference. The percentages help prioritize
investigation in [#20](https://github.com/git-rust/git-crab/issues/20).
The [comparison](../qa/ce_visual.py) requires an exact match.
This run used fresh stores and does not cover migration or recovery.
GitCrab binary SHA-256 was `ce56b98c3d8786d9fa1587a5b3746b9f1751a5ce3d328c11e58cb0bf19755ac6`.

### README preview

The [isolated README comparison](https://github.com/git-rust/git-crab/actions/runs/51962018157/job/160657208959) passed on `c783f17`. The [README preview checks](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tools/e8/exchange.md#readme-preview) record the role-specific assertions. The separate diff job failed during completion on CE and remains open under [#46](https://github.com/git-rust/git-crab/issues/46).

### Paired profiles on 26 December

Five of six jobs passed in [run 52019481597](https://github.com/git-rust/git-crab/actions/runs/52019481597).
Each job compared GitLab FOSS CE 19.6.2 (`1d622aeef06`) with
[GitCrab `999b3542`](https://github.com/git-rust/git-crab/commit/999b35422ac88e0462e58d0756767eac670c1443)
on fresh data. All six reported the same GitCrab binary SHA-256,
`720896384fa70f165451bab52a273ac15de360107844198a7a9337035f34fdee`.

| Profile | Result on this build |
| --- | --- |
| [REST dispatch](https://github.com/git-rust/git-crab/actions/runs/52019481597/job/160840253516) | All five probes matched across four registered routes. The unknown integration slug was a negative control. |
| [Git LFS](https://github.com/git-rust/git-crab/actions/runs/52019481597/job/160840253559) | With `git-lfs/3.8.1`, the HTTP transfer, role, lock and revocation scenario passed once per side. SSH was outside this profile. |
| [Rebase](https://github.com/git-rust/git-crab/actions/runs/52019481597/job/160840253316) | Passed. See the [rebase checklist](compatibility.md#merge-request-rebase). |
| [README](https://github.com/git-rust/git-crab/actions/runs/52019481597/job/160840253546) | Both sides passed five shared summary checks and seven browser checks. GitCrab also passed its activity check. |
| [Diff](https://github.com/git-rust/git-crab/actions/runs/52019481597/job/160840253611) | Both sides passed diff readiness and the changed and unchanged blob checks once. |
| [GraphQL](https://github.com/git-rust/git-crab/actions/runs/52019481597/job/160840253613) | Failed. Both sides completed 136 requests. In static validation, 66 of 67 documents passed against both live schemas. Only GitCrab accepted `workspaceAutocompleteUsersSearch`. Of 953 CE root signatures, 32 matched, 80 differed and 841 were missing. |

The GraphQL response comparison found 133 matches and two known CE missing-field
responses. The remaining pair differed for the owner's `workItemNotesByIid`
request. The run did not establish the cause.

The [REST client](https://github.com/git-rust/git-crab/blob/999b35422ac88e0462e58d0756767eac670c1443/tests/compat/route_observations.py)
verified project and group Asana updates, a raw job artifact on a branch containing a slash
and file HEAD with eight metadata headers. It checked denials and read back stored data.
The [catalog](../tests/compat/README.md#rest-dispatch-and-paired-evidence) recorded
4 verified, 0 divergent, 0 unsupported and 1,540 untested routes.
The separate count of 656 matching signatures measures route shape.
The paired observations had SHA-256 `be1c4d3f270fabb764eba605c50ce5be3e659390f88f6205cd367cbd70feefe5`.
These jobs did not exercise database exchange, post-restore writes or rollback.

### Isolated comparisons on 27 December

Five of ten jobs passed on [GitCrab `f1b0e154`](https://github.com/git-rust/git-crab/commit/f1b0e1542192c352c360bd9986fd8534464bcaa1)
with GitLab FOSS CE 19.6.2. Full replacement remains **NO-GO**.
These jobs lack a two-way exchange and paired rollback on a single build.

The first six jobs in the table reported GitCrab binary SHA-256
`1cb69d4b086c9cdaacbf393a935f71e6430d3aeb377ff31a7cc60d127167117e`.
Import and restore reported `ab449986127b1a005c6af6cde116d8ee3fe50c09f968d92824e5a8043737f92d`.
Binary digests for Runner, native QA and design QA remain unverified here.

| Job | Result | Observations |
| --- | --- | --- |
| [REST dispatch](https://github.com/git-rust/git-crab/actions/runs/52044810689/job/160921777891) | Passed | Five probes matched across four routes. The other 1,540 routes were untested. |
| [Git LFS](https://github.com/git-rust/git-crab/actions/runs/52044810689/job/160921778198) | Passed | The paired scenario ran once per side. |
| [README](https://github.com/git-rust/git-crab/actions/runs/52044810689/job/160921778244) | Passed | Both sides passed seven browser checks. GitCrab passed six summary checks and CE passed five. |
| [Diff](https://github.com/git-rust/git-crab/actions/runs/52044810689/job/160921778180) | Passed | GitCrab and CE each passed the readiness and blob checks. |
| [Rebase](https://github.com/git-rust/git-crab/actions/runs/52044810689/job/160921778184) | Failed | GitCrab passed six of six checkpoints. CE confirmed three and stopped at `rebase.conflict`. |
| [GraphQL](https://github.com/git-rust/git-crab/actions/runs/52044810689/job/160921778138) | Failed | Of 136 response pairs, 134 matched and two showed a known missing field on CE. Schema validation passed for 67 of 67 documents on GitCrab and 66 on CE. |
| [Import and restore](https://github.com/git-rust/git-crab/actions/runs/52044810696/job/160921777373) | Passed | All ten checks passed with no skips. |
| [Runner](https://github.com/git-rust/git-crab/actions/runs/52044810774/job/160921777594) | Failed | The last confirmed step was `ce.receiver-allowed`. Push delivery remains unverified. |
| [Native QA and REST schemas](https://github.com/git-rust/git-crab/actions/runs/52044810905/job/160921777876) | Failed | Each side passed four of nine QA examples and all 14 REST schema checks. |
| [Design QA](https://github.com/git-rust/git-crab/actions/runs/52044810905/job/160921778084) | Failed | Each side verified two uploads and failed the annotation example. |

### Rebase and GraphQL follow-up on 27 December

[Run 52052064570](https://github.com/git-rust/git-crab/actions/runs/52052064570)
on [`c5859096`](https://github.com/git-rust/git-crab/commit/c5859096239d20bf7a40fb11a28bd0a6061bc7f1)
failed one of six profiles against GitLab FOSS CE 19.6.2. All six reported GitCrab
binary SHA-256 `ba00b3cbe33c7769f6b8817e487a909300c143c30e8f09a1a8dd5012cc8d7e5c`.
Of 16 planned stages, 15 passed, one failed and none were skipped or missing.

- [Rebase](https://github.com/git-rust/git-crab/actions/runs/52052064570/job/160945213963) passed all six checks on each side, including the conflict case. The [revised fixture](https://github.com/git-rust/git-crab/blob/c5859096/tests/server/merge_request_versions/rebase.rs#L159-L175) waited for both branch push events before opening the merge request.
- [GraphQL](https://github.com/git-rust/git-crab/actions/runs/52052064570/job/160945213927) matched 134 of 136 response pairs. Two had the known missing field on CE. Separate schema validation passed for 67 of 67 documents on GitCrab and 66 on CE. For `workspaceAutocompleteUsersSearch`, the CE schema gave [two selections of `compositeIdentityEnforced`](https://github.com/git-rust/git-crab/blob/c5859096/tests/compat/graphql_catalog.cjs#L438-L446) conflicting return types, `Boolean!` and `Boolean`. Of 953 CE root signatures, 32 matched, 80 differed and 841 were missing.
- [REST](https://github.com/git-rust/git-crab/actions/runs/52052064570/job/160945213626) matched five probes across four routes, leaving 1,540 routes untested. [Git LFS](https://github.com/git-rust/git-crab/actions/runs/52052064570/job/160945213858), [README](https://github.com/git-rust/git-crab/actions/runs/52052064570/job/160945213903) and [diff](https://github.com/git-rust/git-crab/actions/runs/52052064570/job/160945213967) passed.

The [access comparison](https://github.com/git-rust/git-crab/issues/39#issuecomment-8111300327)
used a separate GitCrab build, `b730e785`. All 92 decisions per phase agreed
on CE, the converted copy and a fresh restore. Six HTTP status differences
preserved the denials. Full replacement remains **NO-GO**. The two runs
lack a common build, paired load measurements and a two-way rollback.

### Import and Runner on 27 December

Two isolated jobs passed against GitLab FOSS CE 19.6.2 at `1d622aeef06`.
Both used [GitCrab `eaf13da2`](https://github.com/git-rust/git-crab/commit/eaf13da2d3267553b77b48ac7b6c1fa3c7290f2a)
with binary SHA-256 `eb64ecedf2dbb0e877edda4502da7aefd81063f2a27f7dadaba4435279504f8c`.

- [Import and restore](https://github.com/git-rust/git-crab/actions/runs/52063688931/job/160982313795) passed all ten checkpoints with no skips. A separate review with two versions retained by tags survived restore and two replays. For [two reviews with deleted source branches](https://github.com/git-rust/git-crab/issues/31), the job checked all four versions only on CE.
- [Runner 19.6.0](https://github.com/git-rust/git-crab/actions/runs/52063684864/job/160982300234) verified a push on CE and another on the converted GitCrab copy. Each produced one accepted webhook and one pipeline. Two jobs succeeded per pipeline and the untagged job was canceled before it started. On each side Runner retried the producer trace after a lost acknowledgment. [Replay and restart](https://github.com/git-rust/git-crab/issues/40#issuecomment-8113258923) created no additional work on GitCrab.

The jobs used separate fixtures. Neither ran both [exchange rounds](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tools/e8/exchange.md).
The [21 capability gaps](https://github.com/git-rust/git-crab-compat/blob/main/benchmark/tools/e8/coverage.json) still include webhooks,
merge requests, reviews and import/export. Full replacement remains **NO-GO**.

### Firefox QA on 27 December

Two jobs compared [GitCrab `a2e80d6c`](https://github.com/git-rust/git-crab/commit/a2e80d6ccf0ef3c76e03ef2e29a14b8a5ef050bd)
with GitLab FOSS CE 19.6.2 (`1d622aeef06`) using Firefox 161.0 and geckodriver 0.37.1.

- [Native QA](https://github.com/git-rust/git-crab/actions/runs/52067391677/job/160994085522) passed all nine selected RSpec examples and all 14 REST schema checks on each side in round A. There were no failures, pending examples, skips or setup errors. The selection left 359 of 368 QA IDs untested. [#43](https://github.com/git-rust/git-crab/issues/43) tracks the link between results, candidate and round.
- [Design QA](https://github.com/git-rust/git-crab/actions/runs/52067391677/job/160994085853) verified two PNG uploads in separate private projects on each side. The GIF annotation example passed once per side in another project. A fresh query confirmed a positive note count. This closed [#213](https://github.com/git-rust/git-crab/issues/213). These checks are separate from the nine native examples.

Neither job tested Chrome, round B or a restored system.

### Import after branch deletion on 27 December

The [import job](https://github.com/git-rust/git-crab/actions/runs/52069253802/job/161000030500)
on [GitCrab `61f960f1`](https://github.com/git-rust/git-crab/commit/61f960f13a73b306396a6bbb8c92c54b834b4770)
passed 30 offline checks. All ten import checkpoints against CE 19.6.2 passed with no skips.
After deleting the source branch, the job [fetched only `main` and two tags](https://github.com/git-rust/git-crab/blob/61f960f13a73b306396a6bbb8c92c54b834b4770/deploy/ce_review_history.py#L81-L93)
into an empty repository. Both versions of one closed merge request, a historical
approval and two notes in a resolved thread survived restore and two replays.
GitCrab binary SHA-256 was `eb64ecedf2dbb0e877edda4502da7aefd81063f2a27f7dadaba4435279504f8c`.

Two other merge requests, including one from a fork, still have [CE-only evidence](https://github.com/git-rust/git-crab/issues/31)
for four versions and two resolved threads. The [local history check](https://github.com/git-rust/git-crab/pull/662)
ran only on synthetic offline data. The job did not include the [additional identity checks](https://github.com/git-rust/git-crab/pull/665).

## Evidence still required

Full replacement remains **NO-GO**. GitCrab `386a6902` embeds migrations through
[382](https://github.com/git-rust/git-crab/blob/386a6902523a8045584cf4100db781561697d14e/migrations/0382_issue_review_mentions.sql).
The [reverse converter](https://github.com/git-rust/git-crab/blob/386a6902523a8045584cf4100db781561697d14e/tools/e8/reverse/schema.sh#L4-L9)
accepts schema versions 284 through 301. This blocks conversion back to CE for
that build in [#55](https://github.com/git-rust/git-crab/issues/55).

A single candidate still needs both workload rounds, verified conversion in both directions, rollback with the full workload and matched resource measurements.

Keep each candidate summary separate. Link the exact input identity and redacted results for [contract coverage](https://github.com/git-rust/git-crab/issues/26), [storage](https://github.com/git-rust/git-crab/issues/34), [registry](https://github.com/git-rust/git-crab/issues/35), [freeze](https://github.com/git-rust/git-crab/issues/36), [delivery](https://github.com/git-rust/git-crab/issues/37), [rollback](https://github.com/git-rust/git-crab/issues/38), [effective access](https://github.com/git-rust/git-crab/issues/39), [Runner](https://github.com/git-rust/git-crab/issues/40), [QA](https://github.com/git-rust/git-crab/issues/43) and [capacity](https://github.com/git-rust/git-crab/issues/53). Record the resulting decision under [#55](https://github.com/git-rust/git-crab/issues/55). The [replacement tracker](https://github.com/git-rust/git-crab/issues/22) remains open while required evidence is missing.
