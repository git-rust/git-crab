# Direct database swap

**Replay blocked.** GitCrab `58ccee643db4f43a16f5182710dc3d08058a76d7` and GitLab CE 19.6.2 `1d622aeef067af01274e9569ac3760c8c15c7e1d`.

Paired contracts evaluated **127** · Failures **38**

Startup failures **2** · Targets without startup evidence **0**

GitCrab executable SHA-256 `e643cc3263900dc883d0df34ecb5c8c9ee8f89df68218fcea35390c25938de51`, source changes `False`.

Reference image `gitlab/gitlab-ce@sha256:926ff73d53698c1e3724e65a8be5cc980bd18104f87db6d8d461c6f7a84d7bba`. JSON checks use CE 19.6.2 + projections.

A compares two fresh installations. B starts GitCrab on the frozen CE copy. C starts the CE web stack on a separate GitCrab copy. D summarizes these observations.

## Workload checks by target

| Target | Startup | Executed | Passed | Failed | Skipped | Errors |
|---|---|---:|---:|---:|---:|---:|
| ce · GitLab CE | started | 127 | 126 | 1 | 0 | 0 |
| rust · GitCrab | started | 127 | 124 | 3 | 0 | 0 |
| B · GitCrab on CE data | startup failed | — | — | — | — | 1 |
| C · CE on GitCrab data | startup failed | — | — | — | — | 4 |

Upstream JSON Schema checks performed per target — ce 12, rust 12, B 0, C 0.

**ce MR preparation.** The first read reported `preparing`. The following fields changed by the later read after note creation and reopening. `changes_count`, `prepared_at`, `diff_refs`, `merge_status`, `detailed_merge_status`. Treat the early schema result and these timing-sensitive differences as provisional.

## Database copies

| Field | B | C |
|---|---|---|
| git_contents_equal | True | True |
| git_head_files | 2 | 1 |
| issues | 2 | 2 |
| merge_requests | 1 | 1 |
| postgres | 180007 | 180007 |
| project_id_type | bigint | uuid |
| projects | 1 | 1 |
| source_postgres | — | 160002 |
| sqlx_table_after | True | — |
| sqlx_table_before | False | True |
| tables | 1142 | 208 |

## ActiveRecord probes

These diagnostic transactions run separately from the application. Successful writes roll back. The results do not count toward replay coverage.

| Target | Operation | Diagnostic result |
|---|---|---|
| C | read | ActiveRecord::StatementInvalid, PG::UndefinedColumn, SQLSTATE 42703, column projects.path does not exist |
| C | write | ActiveModel::UnknownAttributeError, unknown attribute 'author_id' for SwapIssue |

## Paired contracts

Each case counts once. A failed assertion or a response difference fails a paired case. Skipped, missing and blocked cases prevent a pass. If a target cannot start, only its peer's individual results are available.

| Phase | Pairing | Passed | Failed | Skipped | Missing | Blocked cases |
|---|---|---:|---:|---:|---:|---:|
| seed | evaluated | 89 | 38 | 0 | 0 | 0 |
| replay | blocked | — | — | — | — | 118 |

`diff.json` contains 623 differing paths. IDs, timestamps, local origins, hashes and sensitive fields are normalized.

### Seed

| Case | ce | rust | Result | Differences |
|---|---|---|---|---:|
| auth.guest | passed 401 | passed 401 | failed | 1 |
| auth.invalid | passed 401 | passed 401 | failed | 1 |
| auth.owner | passed 200 | passed 200 | failed | 16 |
| auth.owner.active | passed | passed | passed | 0 |
| auth.owner.self | passed 200 | passed 200 | passed | 0 |
| auth.owner.stable | passed | passed | passed | 0 |
| auth.owner.token.stable | passed | passed | passed | 0 |
| auth.owner.username | passed | passed | passed | 0 |
| auth.reader | passed 200 | passed 200 | failed | 16 |
| auth.reader.active | passed | passed | passed | 0 |
| auth.reader.self | passed 200 | passed 200 | passed | 0 |
| auth.reader.stable | passed | passed | passed | 0 |
| auth.reader.token.stable | passed | passed | passed | 0 |
| auth.reader.username | passed | passed | passed | 0 |
| auth.revoke | passed 204 | passed 204 | passed | 0 |
| auth.revoked.denied | passed 401 | passed 401 | failed | 3 |
| auth.revoked.flags | passed | passed | passed | 0 |
| auth.revoked.read | passed 200 | passed 200 | passed | 0 |
| auth.temporary | passed 200 | passed 200 | passed | 0 |
| git.api.compare | passed 200 | passed 200 | failed | 1 |
| git.api.diff | passed | passed | passed | 0 |
| git.api.file | passed 200 | passed 200 | passed | 0 |
| git.api.file_bytes | passed | passed | passed | 0 |
| git.api.main | passed 200 | passed 200 | passed | 0 |
| git.api.main_id | passed | passed | passed | 0 |
| git.api.tag | passed 200 | passed 200 | failed | 1 |
| git.api.tag_id | passed | passed | passed | 0 |
| git.api.topic | passed 200 | passed 200 | passed | 0 |
| git.api.topic_id | passed | passed | passed | 0 |
| git.http.default_branch | passed | passed | passed | 0 |
| git.http.denied_ref_absent | passed | passed | passed | 0 |
| git.http.initial_refs | passed | passed | passed | 0 |
| git.http.initially_empty | passed | passed | passed | 0 |
| git.http.main | passed | passed | passed | 0 |
| git.http.push_main | passed | passed | passed | 0 |
| git.http.push_tag | passed | passed | passed | 0 |
| git.http.push_topic | passed | passed | passed | 0 |
| git.http.reader_clone | passed | passed | passed | 0 |
| git.http.reader_push_denied | passed | passed | passed | 0 |
| git.http.tag | passed | passed | passed | 0 |
| git.http.topic | passed | passed | passed | 0 |
| git.http.verify_denied | passed | passed | passed | 0 |
| git.ssh.branch | passed | passed | passed | 0 |
| git.ssh.clone | passed | passed | passed | 0 |
| git.ssh.main | passed | passed | passed | 0 |
| git.ssh.push | passed | passed | passed | 0 |
| git.ssh.read_back | passed | passed | passed | 0 |
| git.ssh.register | passed 201 | passed 201 | failed | 1 |
| git.ssh.revoke | passed 204 | passed 204 | passed | 0 |
| git.ssh.topic | passed | passed | passed | 0 |
| groups.create | passed 201 | passed 201 | failed | 30 |
| groups.id.stable | passed | passed | passed | 0 |
| groups.members | passed 200 | failed 200 · Schema errors $[0].web_url missing | failed | 6 |
| groups.outsider | passed 404 | passed 404 | passed | 0 |
| groups.owner | passed | passed | passed | 0 |
| groups.private | passed | passed | passed | 0 |
| groups.read | passed 200 | passed 200 | failed | 33 |
| issues.anonymous | passed 404 | passed 404 | passed | 0 |
| issues.close | passed 200 | passed 200 | failed | 13 |
| issues.close.state | passed | passed | passed | 0 |
| issues.create | passed 201 | passed 201 | failed | 13 |
| issues.id.stable | passed | passed | passed | 0 |
| issues.iid.stable | passed | passed | passed | 0 |
| issues.inherited | passed | passed | passed | 0 |
| issues.invalid | passed 400 | passed 400 | passed | 0 |
| issues.label | passed | passed | passed | 0 |
| issues.missing | passed 404 | passed 404 | passed | 0 |
| issues.next | passed 201 | passed 201 | failed | 13 |
| issues.note.add | passed 201 | passed 201 | failed | 3 |
| issues.note.list | passed 200 | passed 200 | failed | 3 |
| issues.note.visible | passed | passed | passed | 0 |
| issues.outsider | passed 404 | passed 404 | passed | 0 |
| issues.page.1 | passed 200 | passed 200 | failed | 13 |
| issues.page.1.iid | passed | passed | passed | 0 |
| issues.page.2 | passed 200 | passed 200 | failed | 13 |
| issues.page.2.iid | passed | passed | passed | 0 |
| issues.page.3 | passed 200 | passed 200 | failed | 2 |
| issues.page.3.empty | passed | passed | passed | 0 |
| issues.persisted | passed | passed | passed | 0 |
| issues.read | passed 200 | passed 200 | failed | 13 |
| issues.reopen | passed 200 | passed 200 | failed | 13 |
| issues.reopen.state | passed | passed | passed | 0 |
| issues.repeat | passed 200 | passed 200 | failed | 13 |
| issues.second.stable | passed | passed | passed | 0 |
| labels.create | passed 201 | passed 201 | failed | 1 |
| labels.id.stable | passed | passed | passed | 0 |
| labels.read | passed 200 | passed 200 | failed | 1 |
| labels.saved | passed | passed | passed | 0 |
| mr.anonymous | passed 404 | passed 404 | failed | 1 |
| mr.branches | passed | passed | passed | 0 |
| mr.close | passed 200 | passed 200 | failed | 28 |
| mr.close.state | passed | passed | passed | 0 |
| mr.create | passed 201 | passed 201 | failed | 29 |
| mr.id.stable | passed | passed | passed | 0 |
| mr.iid.stable | passed | passed | passed | 0 |
| mr.inherited | passed | passed | passed | 0 |
| mr.note.add | passed 201 | passed 201 | failed | 3 |
| mr.note.list | passed 200 | passed 200 | failed | 3 |
| mr.note.visible | passed | passed | passed | 0 |
| mr.persisted | passed | passed | passed | 0 |
| mr.read | failed 200 · Schema errors public_api/v4/merge_request.json rejected response (1 errors) | failed 200 · Schema errors public_api/v4/merge_request.json rejected response (2 errors) | failed | 30 |
| mr.reopen | passed 200 | passed 200 | failed | 27 |
| mr.reopen.state | passed | passed | passed | 0 |
| mr.repeat | passed 200 | failed 200 · Schema errors public_api/v4/merge_request.json rejected response (2 errors) | failed | 28 |
| perf.success | passed | passed | passed | 0 |
| projects.allowed | passed 200 | passed 200 | failed | 48 |
| projects.anonymous | passed 404 | passed 404 | passed | 0 |
| projects.ci.disabled | passed | passed | passed | 0 |
| projects.create | passed 201 | passed 201 | failed | 66 |
| projects.denied | passed 403 | passed 403 | passed | 0 |
| projects.grant | passed 201 | passed 201 | failed | 2 |
| projects.id.stable | passed | passed | passed | 0 |
| projects.members | passed 200 | passed 200 | failed | 3 |
| projects.outsider | passed 404 | passed 404 | passed | 0 |
| projects.private | passed | passed | passed | 0 |
| projects.read | passed 200 | passed 200 | failed | 66 |
| projects.reader.id | passed | passed | passed | 0 |
| projects.repeat | passed 200 | passed 200 | failed | 66 |
| projects.reporter | passed | passed | passed | 0 |
| projects.unchanged | passed | passed | passed | 0 |
| users.distinct | passed | passed | passed | 0 |
| users.empty | passed | passed | passed | 0 |
| users.missing | passed 200 | passed 200 | passed | 0 |
| users.owner | passed 200 | passed 200 | passed | 0 |
| users.owner.match | passed | passed | passed | 0 |
| users.reader | passed 200 | passed 200 | passed | 0 |
| users.reader.match | passed | passed | passed | 0 |

### Replay

Comparison blocked by unavailable targets (B, C).

| Case | B | C | Result | Differences |
|---|---|---|---|---:|
| auth.guest | blocked | blocked | blocked | — |
| auth.invalid | blocked | blocked | blocked | — |
| auth.owner | blocked | blocked | blocked | — |
| auth.owner.active | blocked | blocked | blocked | — |
| auth.owner.self | blocked | blocked | blocked | — |
| auth.owner.stable | blocked | blocked | blocked | — |
| auth.owner.token.stable | blocked | blocked | blocked | — |
| auth.owner.username | blocked | blocked | blocked | — |
| auth.reader | blocked | blocked | blocked | — |
| auth.reader.active | blocked | blocked | blocked | — |
| auth.reader.self | blocked | blocked | blocked | — |
| auth.reader.stable | blocked | blocked | blocked | — |
| auth.reader.token.stable | blocked | blocked | blocked | — |
| auth.reader.username | blocked | blocked | blocked | — |
| auth.revoked.denied | blocked | blocked | blocked | — |
| auth.revoked.flags | blocked | blocked | blocked | — |
| auth.revoked.read | blocked | blocked | blocked | — |
| fixture.ids | blocked | blocked | blocked | — |
| git.api.compare | blocked | blocked | blocked | — |
| git.api.diff | blocked | blocked | blocked | — |
| git.api.file | blocked | blocked | blocked | — |
| git.api.file_bytes | blocked | blocked | blocked | — |
| git.api.main | blocked | blocked | blocked | — |
| git.api.main_id | blocked | blocked | blocked | — |
| git.api.tag | blocked | blocked | blocked | — |
| git.api.tag_id | blocked | blocked | blocked | — |
| git.api.topic | blocked | blocked | blocked | — |
| git.api.topic_id | blocked | blocked | blocked | — |
| git.http.default_branch | blocked | blocked | blocked | — |
| git.http.denied_ref_absent | blocked | blocked | blocked | — |
| git.http.fetch_replay | blocked | blocked | blocked | — |
| git.http.main | blocked | blocked | blocked | — |
| git.http.new_branch | blocked | blocked | blocked | — |
| git.http.push_replay | blocked | blocked | blocked | — |
| git.http.reader_clone | blocked | blocked | blocked | — |
| git.http.reader_push_denied | blocked | blocked | blocked | — |
| git.http.replay | blocked | blocked | blocked | — |
| git.http.tag | blocked | blocked | blocked | — |
| git.http.topic | blocked | blocked | blocked | — |
| git.http.verify_denied | blocked | blocked | blocked | — |
| git.ssh.branch | blocked | blocked | blocked | — |
| git.ssh.clone | blocked | blocked | blocked | — |
| git.ssh.main | blocked | blocked | blocked | — |
| git.ssh.preserved | blocked | blocked | blocked | — |
| git.ssh.push | blocked | blocked | blocked | — |
| git.ssh.read_back | blocked | blocked | blocked | — |
| git.ssh.register | blocked | blocked | blocked | — |
| git.ssh.revoke | blocked | blocked | blocked | — |
| git.ssh.topic | blocked | blocked | blocked | — |
| groups.members | blocked | blocked | blocked | — |
| groups.owner | blocked | blocked | blocked | — |
| groups.private | blocked | blocked | blocked | — |
| groups.read | blocked | blocked | blocked | — |
| issues.anonymous | blocked | blocked | blocked | — |
| issues.close | blocked | blocked | blocked | — |
| issues.close.state | blocked | blocked | blocked | — |
| issues.inherited | blocked | blocked | blocked | — |
| issues.invalid | blocked | blocked | blocked | — |
| issues.label | blocked | blocked | blocked | — |
| issues.missing | blocked | blocked | blocked | — |
| issues.next | blocked | blocked | blocked | — |
| issues.note.add | blocked | blocked | blocked | — |
| issues.note.inherited | blocked | blocked | blocked | — |
| issues.note.list | blocked | blocked | blocked | — |
| issues.note.new | blocked | blocked | blocked | — |
| issues.note.preserved | blocked | blocked | blocked | — |
| issues.note.visible | blocked | blocked | blocked | — |
| issues.page.1 | blocked | blocked | blocked | — |
| issues.page.1.iid | blocked | blocked | blocked | — |
| issues.page.2 | blocked | blocked | blocked | — |
| issues.page.2.iid | blocked | blocked | blocked | — |
| issues.page.3 | blocked | blocked | blocked | — |
| issues.page.3.iid | blocked | blocked | blocked | — |
| issues.page.4 | blocked | blocked | blocked | — |
| issues.page.4.empty | blocked | blocked | blocked | — |
| issues.persisted | blocked | blocked | blocked | — |
| issues.read | blocked | blocked | blocked | — |
| issues.reopen | blocked | blocked | blocked | — |
| issues.reopen.state | blocked | blocked | blocked | — |
| issues.repeat | blocked | blocked | blocked | — |
| issues.sequence | blocked | blocked | blocked | — |
| labels.read | blocked | blocked | blocked | — |
| labels.saved | blocked | blocked | blocked | — |
| mr.anonymous | blocked | blocked | blocked | — |
| mr.branches | blocked | blocked | blocked | — |
| mr.close | blocked | blocked | blocked | — |
| mr.close.state | blocked | blocked | blocked | — |
| mr.inherited | blocked | blocked | blocked | — |
| mr.note.add | blocked | blocked | blocked | — |
| mr.note.inherited | blocked | blocked | blocked | — |
| mr.note.list | blocked | blocked | blocked | — |
| mr.note.new | blocked | blocked | blocked | — |
| mr.note.preserved | blocked | blocked | blocked | — |
| mr.note.visible | blocked | blocked | blocked | — |
| mr.persisted | blocked | blocked | blocked | — |
| mr.read | blocked | blocked | blocked | — |
| mr.reopen | blocked | blocked | blocked | — |
| mr.reopen.state | blocked | blocked | blocked | — |
| mr.repeat | blocked | blocked | blocked | — |
| perf.success | blocked | blocked | blocked | — |
| projects.allowed | blocked | blocked | blocked | — |
| projects.anonymous | blocked | blocked | blocked | — |
| projects.ci.disabled | blocked | blocked | blocked | — |
| projects.denied | blocked | blocked | blocked | — |
| projects.members | blocked | blocked | blocked | — |
| projects.private | blocked | blocked | blocked | — |
| projects.read | blocked | blocked | blocked | — |
| projects.reader.id | blocked | blocked | blocked | — |
| projects.repeat | blocked | blocked | blocked | — |
| projects.reporter | blocked | blocked | blocked | — |
| projects.unchanged | blocked | blocked | blocked | — |
| users.distinct | blocked | blocked | blocked | — |
| users.empty | blocked | blocked | blocked | — |
| users.missing | blocked | blocked | blocked | — |
| users.owner | blocked | blocked | blocked | — |
| users.owner.match | blocked | blocked | blocked | — |
| users.reader | blocked | blocked | blocked | — |
| users.reader.match | blocked | blocked | blocked | — |

## Measurements

Compare only successful runs with equal workloads and measurement scopes.

| Metric | ce | rust | B | C |
|---|---|---|---|---|
| failures | 0 | 0 | — | — |
| mean_mib | 1003.93 | 183.66 | — | — |
| p50_ms | 103.14 | 46.11 | — | — |
| p95_ms | 347.59 | 74.71 | — | — |
| p99_ms | 756.49 | 107.84 | — | — |
| peak_mib | 1007.88 | 183.83 | — | — |
| rps | 7.08 | 23.48 | — | — |
| samples | 100 | 100 | — | — |
| scope | web process PSS, MiB (database and auxiliary services excluded) | web process PSS, MiB (database and auxiliary services excluded) | — | — |

## Errors

- B — while executing migration 1: error returned from database: relation "projects" already exists
- C — Rails unavailable, last HTTP status 502
- C — ActiveRecord::StatementInvalid
- C — PG::UndefinedTable
- C — relation "application_settings" does not exist

## Next fixes

- Review failed scenario assertions on GitLab CE.
- Review failed scenario assertions on GitCrab.
- Resolve the startup error for GitCrab on CE data and retry on a fresh copy.
- Resolve the startup error for CE on GitCrab data and retry on a fresh copy.
- Reconcile seed / auth.guest starting at /body/message.
- Reconcile seed / auth.invalid starting at /body/message.
- Reconcile seed / auth.owner starting at /body/color_scheme_id.
- Reconcile seed / auth.reader starting at /body/color_scheme_id.
- Reconcile seed / auth.revoked.denied starting at /body/error.
- Reconcile seed / git.api.compare starting at /body/diffs/0/generated_file.
- Reconcile seed / git.api.tag starting at /body/message.
- Reconcile seed / git.ssh.register starting at /body/fingerprint.
- Reconcile seed / groups.create starting at /body/access_level.
- Reconcile seed / groups.members starting at /body/0/avatar_url.
- Reconcile seed / groups.read starting at /body/access_level.
- Reconcile seed / issues.close starting at /body/_links.
- Reconcile seed / issues.create starting at /body/_links.
- Reconcile seed / issues.next starting at /body/_links.
- Reconcile seed / issues.note.add starting at /body/commands_changes.
- Reconcile seed / issues.note.list starting at /body/0/commands_changes.
- Reconcile seed / issues.page.1 starting at /body/0/_links.
- Reconcile seed / issues.page.2 starting at /body/0/_links.
- Reconcile seed / issues.page.3 starting at /headers/link/2.
- Reconcile seed / issues.read starting at /body/_links.
- Reconcile seed / issues.reopen starting at /body/_links.
- Reconcile seed / issues.repeat starting at /body/_links.
- Reconcile seed / labels.create starting at /body/description.
- Reconcile seed / labels.read starting at /body/description.
- Reconcile seed / mr.anonymous starting at /body/message.
- Reconcile seed / mr.close starting at /body/author/bot.
- Reconcile seed / mr.create starting at /body/author/bot.
- Reconcile seed / mr.note.add starting at /body/commands_changes.
- Reconcile seed / mr.note.list starting at /body/0/commands_changes.
- Reconcile seed / mr.read starting at /body/author/bot.
- Reconcile seed / mr.reopen starting at /body/author/bot.
- Reconcile seed / mr.repeat starting at /body/author/bot.
- Reconcile seed / projects.allowed starting at /body/_links.
- Reconcile seed / projects.create starting at /body/_links.
- Reconcile seed / projects.grant starting at /body/created_at.
- Reconcile seed / projects.members starting at /body/0/created_at.
- Reconcile seed / projects.read starting at /body/_links.
- Reconcile seed / projects.repeat starting at /body/_links.

## Appendix of response differences

Rows group cases with identical JSON Pointers and typed values. An empty pointer (`""`) refers to the entire case. Only long objects and arrays are shortened. See `diff.json` for their full values.

### Seed differences

| Cases | JSON Pointer | ce | rust |
|---|---|---|---|
| issues.page.1, issues.page.2 | ` /body/0/_links ` | object ` {"award_emoji":"<origin>/api/v4/projects/<id>/issues/<id>/award_emoji","closed_as_duplicate_of":null,"notes":"<origin>/a… ` | missing |
| groups.members | ` /body/0/avatar_url ` | string ` "<redacted>" ` | missing |
| issues.note.list, mr.note.list | ` /body/0/commands_changes ` | object ` {} ` | missing |
| groups.members, projects.members | ` /body/0/created_at ` | string ` "<dynamic>" ` | missing |
| issues.page.1, issues.page.2 | ` /body/0/has_tasks ` | boolean ` true ` | missing |
| issues.note.list, mr.note.list | ` /body/0/imported ` | boolean ` false ` | missing |
| issues.note.list, mr.note.list | ` /body/0/imported_from ` | string ` "none" ` | missing |
| groups.members | ` /body/0/locked ` | boolean ` false ` | missing |
| issues.page.1, issues.page.2 | ` /body/0/merge_requests_count ` | integer ` 0 ` | missing |
| issues.page.1, issues.page.2 | ` /body/0/moved_to_id ` | null | missing |
| groups.members | ` /body/0/public_email ` | null | missing |
| issues.page.1 | ` /body/0/references/relative ` | string ` "#1" ` | missing |
| issues.page.2 | ` /body/0/references/relative ` | string ` "#2" ` | missing |
| issues.page.1, issues.page.2 | ` /body/0/service_desk_reply_to ` | null | missing |
| issues.page.1, issues.page.2 | ` /body/0/severity ` | string ` "UNKNOWN" ` | missing |
| issues.page.1, issues.page.2 | ` /body/0/task_completion_status ` | object ` {"completed_count":0,"count":0} ` | missing |
| issues.page.1, issues.page.2 | ` /body/0/task_status ` | string ` "" ` | missing |
| issues.page.1, issues.page.2 | ` /body/0/time_stats ` | object ` {"human_time_estimate":null,"human_total_time_spent":null,"time_estimate":0,"total_time_spent":0} ` | missing |
| groups.members | ` /body/0/two_factor_enabled ` | boolean ` false ` | missing |
| issues.page.1, issues.page.2 | ` /body/0/type ` | string ` "ISSUE" ` | missing |
| issues.page.1, issues.page.2 | ` /body/0/user_permissions ` | missing | object ` {"can_delete":true,"can_set_issue_metadata":true,"can_update":true} ` |
| issues.page.1, issues.page.2 | ` /body/0/web_url ` | string ` "<origin>/swap-lab/sample/-/work_items/<id>" ` | string ` "<origin>/swap-lab/sample/-/issues/<id>" ` |
| groups.members | ` /body/0/web_url ` | string ` "<redacted>" ` | missing |
| projects.members | ` /body/1/created_at ` | string ` "<dynamic>" ` | missing |
| projects.members | ` /body/1/created_by ` | object ` {"avatar_url":"<redacted>","id":0,"locked":false,"name":"<redacted>","public_email":null,"state":"active","username":"<r… ` | missing |
| issues.close, issues.create, issues.next, issues.read, issues.reopen, issues.repeat | ` /body/_links ` | object ` {"award_emoji":"<origin>/api/v4/projects/<id>/issues/<id>/award_emoji","closed_as_duplicate_of":null,"notes":"<origin>/a… ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/_links ` | object ` {"cluster_agents":"<origin>/api/v4/projects/<id>/cluster_agents","events":"<origin>/api/v4/projects/<id>/events","issues… ` | missing |
| groups.create, groups.read | ` /body/access_level ` | missing | integer ` 50 ` |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/allow_merge_on_skipped_pipeline ` | null | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/analytics_access_level ` | string ` "enabled" ` | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/author/bot ` | boolean ` false ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/auto_cancel_pending_pipelines ` | string ` "enabled" ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/auto_devops_deploy_strategy ` | string ` "continuous" ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/auto_devops_enabled ` | boolean ` false ` | missing |
| groups.create, groups.read | ` /body/auto_devops_enabled ` | null | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/autoclose_referenced_issues ` | boolean ` true ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/automatic_rebase_enabled ` | boolean ` false ` | missing |
| groups.create, groups.read | ` /body/avatar_url ` | null | missing |
| projects.create, projects.read, projects.repeat | ` /body/build_git_strategy ` | string ` "fetch" ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/can_create_merge_request_in ` | boolean ` true ` | missing |
| mr.create, mr.read | ` /body/changes_count ` | null | missing |
| mr.close, mr.reopen, mr.repeat | ` /body/changes_count ` | string ` "1" ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/ci_config_path ` | null | missing |
| projects.create, projects.read, projects.repeat | ` /body/ci_default_git_depth ` | integer ` 20 ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/ci_delete_pipelines_in_seconds ` | null | missing |
| projects.create, projects.read, projects.repeat | ` /body/ci_display_pipeline_variables ` | boolean ` false ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/ci_id_token_sub_claim_components ` | array ` ["project_path","ref_type","ref"] ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/ci_job_token_scope_enabled ` | boolean ` false ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/ci_push_repository_for_job_token_allowed ` | boolean ` false ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/ci_skip_branch_pipelines_for_mrs ` | boolean ` false ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/cicd_catalog_enabled ` | boolean ` false ` | missing |
| mr.create, mr.read, mr.reopen, mr.repeat | ` /body/closed_by ` | null | missing |
| mr.close | ` /body/closed_by ` | object ` {"avatar_url":"<redacted>","id":0,"locked":false,"name":"<redacted>","public_email":null,"state":"active","username":"<r… ` | missing |
| auth.owner, auth.reader | ` /body/color_scheme_id ` | integer ` 0 ` | missing |
| issues.note.add, mr.note.add | ` /body/commands_changes ` | object ` {} ` | missing |
| auth.owner, auth.reader | ` /body/confirmed_at ` | string ` "<dynamic>" ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/container_expiration_policy ` | object ` {"cadence":"1d","enabled":false,"keep_n":10,"name_regex":".*","name_regex_keep":null,"next_run_at":"<dynamic>","older_th… ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/container_registry_access_level ` | string ` "enabled" ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/container_registry_enabled ` | boolean ` true ` | missing |
| auth.owner, auth.reader, projects.grant | ` /body/created_at ` | string ` "<dynamic>" ` | missing |
| projects.grant | ` /body/created_by ` | object ` {"avatar_url":"<redacted>","id":0,"locked":false,"name":"<redacted>","public_email":null,"state":"active","username":"<r… ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/creator_id ` | integer ` 0 ` | missing |
| groups.create, groups.read | ` /body/crm_enabled ` | boolean ` true ` | missing |
| auth.owner, auth.reader | ` /body/current_sign_in_at ` | null | missing |
| groups.create, groups.read | ` /body/default_branch ` | null | missing |
| groups.create, groups.read | ` /body/default_branch_protection ` | integer ` 2 ` | missing |
| groups.create, groups.read | ` /body/default_branch_protection_defaults ` | object ` {"allow_force_push":false,"allowed_to_merge":[{"access_level":40}],"allowed_to_push":[{"access_level":40}],"developer_ca… ` | missing |
| labels.create, labels.read, mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/description ` | null | string ` "" ` |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/description_html ` | string ` "<p data-sourcepos=\"1:1-1:51\" dir=\"auto\">Temporary private project for the database exchange</p>" ` | missing |
| mr.create, mr.read | ` /body/detailed_merge_status ` | string ` "preparing" ` | string ` "mergeable" ` |
| mr.reopen, mr.repeat | ` /body/detailed_merge_status ` | string ` "unchecked" ` | string ` "mergeable" ` |
| mr.close | ` /body/detailed_merge_status ` | string ` "unchecked" ` | string ` "not_open" ` |
| mr.create, mr.read | ` /body/diff_refs ` | null | object ` {"base_sha":"<dynamic>","head_sha":"<dynamic>","start_sha":"<dynamic>"} ` |
| git.api.compare | ` /body/diffs/0/generated_file ` | null | boolean ` false ` |
| auth.owner, auth.reader | ` /body/discord ` | string ` "<redacted>" ` | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/discussion_locked ` | null | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/downvotes ` | integer ` 0 ` | missing |
| groups.create, groups.read, projects.allowed, projects.create, projects.read, projects.repeat | ` /body/emails_disabled ` | boolean ` false ` | missing |
| groups.create, groups.read, projects.allowed, projects.create, projects.read, projects.repeat | ` /body/emails_enabled ` | boolean ` true ` | missing |
| groups.read | ` /body/enabled_git_access_protocol ` | string ` "all" ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/enforce_auth_checks_on_uploads ` | boolean ` true ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/environments_access_level ` | string ` "enabled" ` | missing |
| auth.revoked.denied | ` /body/error ` | string ` "invalid_token" ` | missing |
| auth.revoked.denied | ` /body/error_description ` | string ` "Token was revoked. You have to re-authorize from the user." ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/feature_flags_access_level ` | string ` "enabled" ` | missing |
| git.ssh.register | ` /body/fingerprint ` | missing | string ` "<redacted>" ` |
| mr.read, mr.repeat | ` /body/first_contribution ` | boolean ` true ` | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/force_remove_source_branch ` | boolean ` true ` | boolean ` false ` |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/forking_access_level ` | string ` "enabled" ` | missing |
| auth.owner, auth.reader | ` /body/github ` | string ` "<redacted>" ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/group_runners_enabled ` | boolean ` true ` | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/has_conflicts ` | boolean ` false ` | missing |
| issues.close, issues.create, issues.next, issues.read, issues.reopen, issues.repeat | ` /body/has_tasks ` | boolean ` true ` | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/head_pipeline ` | null | missing |
| auth.owner, auth.reader | ` /body/identities ` | array ` [] ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/import_error ` | null | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/import_status ` | string ` "none" ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/import_type ` | null | missing |
| projects.create, projects.read, projects.repeat | ` /body/import_url ` | null | missing |
| issues.note.add, mr.close, mr.create, mr.note.add, mr.read, mr.reopen, mr.repeat | ` /body/imported ` | boolean ` false ` | missing |
| issues.note.add, mr.close, mr.create, mr.note.add, mr.read, mr.reopen, mr.repeat | ` /body/imported_from ` | string ` "none" ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/infrastructure_access_level ` | string ` "enabled" ` | missing |
| auth.owner, auth.reader | ` /body/is_admin ` | missing | boolean ` false ` |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/issue_branch_template ` | null | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/jobs_enabled ` | boolean ` false ` | missing |
| groups.create, groups.read | ` /body/kind ` | missing | string ` "group" ` |
| auth.owner, auth.reader | ` /body/last_activity_on ` | string ` "<dynamic>" ` | missing |
| auth.owner, auth.reader | ` /body/last_sign_in_at ` | null | missing |
| auth.owner, auth.reader | ` /body/linkedin ` | string ` "<redacted>" ` | missing |
| auth.owner, auth.reader | ` /body/local_time ` | null | missing |
| groups.create, groups.read | ` /body/lock_math_rendering_limits_enabled ` | boolean ` false ` | missing |
| groups.create, groups.read | ` /body/lock_require_sha_for_merge ` | boolean ` false ` | missing |
| groups.create, groups.read | ` /body/lock_resource_access_token_notify_inherited ` | boolean ` false ` | missing |
| groups.create, groups.read | ` /body/math_rendering_limits_enabled ` | boolean ` true ` | missing |
| groups.create, groups.read, projects.allowed, projects.create, projects.read, projects.repeat | ` /body/max_artifacts_size ` | null | missing |
| groups.create, groups.read | ` /body/mentions_disabled ` | null | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/merge_after ` | null | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/merge_commit_template ` | null | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/merge_error ` | null | missing |
| issues.close, issues.create, issues.next, issues.read, issues.reopen, issues.repeat | ` /body/merge_requests_count ` | integer ` 0 ` | missing |
| mr.create, mr.read | ` /body/merge_status ` | string ` "checking" ` | missing |
| mr.close, mr.reopen, mr.repeat | ` /body/merge_status ` | string ` "unchecked" ` | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/merge_user ` | null | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/merge_when_pipeline_succeeds ` | boolean ` false ` | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/merged_at ` | null | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/merged_by ` | null | missing |
| auth.revoked.denied | ` /body/message ` | missing | string ` "Invalid access token" ` |
| git.api.tag | ` /body/message ` | string ` "" ` | null |
| auth.guest | ` /body/message ` | string ` "401 Unauthorized" ` | string ` "Credentials required" ` |
| auth.invalid | ` /body/message ` | string ` "401 Unauthorized" ` | string ` "Invalid access token" ` |
| mr.anonymous | ` /body/message ` | string ` "404 Project Not Found" ` | string ` "Not found" ` |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/model_experiments_access_level ` | string ` "private" ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/model_registry_access_level ` | string ` "private" ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/monitor_access_level ` | string ` "enabled" ` | missing |
| issues.close, issues.create, issues.next, issues.read, issues.reopen, issues.repeat | ` /body/moved_to_id ` | null | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/mr_default_title_template ` | null | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/only_allow_merge_if_pipeline_succeeds ` | boolean ` false ` | missing |
| groups.create, groups.read | ` /body/organization_id ` | integer ` 0 ` | missing |
| projects.allowed | ` /body/package_registry_access_level ` | string ` "enabled" ` | missing |
| projects.allowed | ` /body/packages_enabled ` | boolean ` true ` | missing |
| groups.create, groups.read | ` /body/pending_deletion ` | missing | boolean ` false ` |
| groups.create, groups.read | ` /body/permanent_deletion_date ` | missing | null |
| projects.create | ` /body/permissions ` | missing | object ` {"group_access":{"access_level":50},"project_access":null} ` |
| projects.read, projects.repeat | ` /body/permissions/group_access/notification_level ` | integer ` 3 ` | missing |
| projects.allowed | ` /body/permissions/project_access/notification_level ` | integer ` 3 ` | missing |
| mr.close, mr.create, mr.read | ` /body/prepared_at ` | null | string ` "<dynamic>" ` |
| groups.create, groups.read | ` /body/prevent_sharing_groups_outside_hierarchy ` | boolean ` false ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/printing_merge_request_link_enabled ` | boolean ` true ` | missing |
| groups.create, groups.read | ` /body/project_creation_level ` | string ` "developer" ` | string ` "maintainer" ` |
| groups.read | ` /body/projects ` | array ` [] ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/protect_merge_request_pipelines ` | boolean ` true ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/readme_url ` | null | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/reference ` | string ` "!1" ` | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/references ` | object ` {"full":"swap-lab/sample!1","relative":"!1","short":"!1"} ` | missing |
| issues.close, issues.create, issues.read, issues.reopen, issues.repeat | ` /body/references/relative ` | string ` "#1" ` | missing |
| issues.next | ` /body/references/relative ` | string ` "#2" ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/remove_source_branch_after_merge ` | boolean ` true ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/repository_object_format ` | string ` "sha1" ` | missing |
| groups.create, groups.read, projects.allowed, projects.create, projects.read, projects.repeat | ` /body/request_access_enabled ` | boolean ` true ` | missing |
| groups.create, groups.read | ` /body/require_sha_for_merge ` | boolean ` false ` | missing |
| groups.create, groups.read | ` /body/require_two_factor_authentication_from_ancestor ` | boolean ` false ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/resolve_outdated_diff_discussions ` | boolean ` false ` | missing |
| groups.create, groups.read | ` /body/resource_access_token_notify_inherited ` | boolean ` false ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/resource_group_default_process_mode ` | string ` "unordered" ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/restrict_user_defined_variables ` | boolean ` false ` | missing |
| projects.create, projects.read, projects.repeat | ` /body/runner_token_expiration_interval ` | null | missing |
| groups.read, projects.create, projects.read, projects.repeat | ` /body/runners_token ` | string ` "<redacted>" ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/security_and_compliance_access_level ` | string ` "private" ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/service_desk_address ` | null | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/service_desk_enabled ` | boolean ` false ` | missing |
| issues.close, issues.create, issues.next, issues.read, issues.reopen, issues.repeat | ` /body/service_desk_reply_to ` | null | missing |
| issues.close, issues.create, issues.next, issues.read, issues.reopen, issues.repeat | ` /body/severity ` | string ` "UNKNOWN" ` | missing |
| groups.create, groups.read | ` /body/share_with_group_lock ` | boolean ` false ` | missing |
| groups.read | ` /body/shared_projects ` | array ` [] ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/shared_runners_enabled ` | boolean ` true ` | missing |
| groups.create, groups.read | ` /body/shared_runners_setting ` | string ` "enabled" ` | missing |
| groups.create | ` /body/shared_with_groups ` | array ` [] ` | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/should_remove_source_branch ` | null | boolean ` false ` |
| groups.create, groups.read, projects.allowed, projects.create, projects.read, projects.repeat | ` /body/show_diff_preview_in_email ` | boolean ` false ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/squash_commit_template ` | null | missing |
| groups.create, groups.read | ` /body/subgroup_creation_level ` | string ` "maintainer" ` | string ` "owner" ` |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/suggestion_commit_message ` | null | missing |
| issues.close, issues.create, issues.next, issues.read, issues.reopen, issues.repeat, mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/task_completion_status ` | object ` {"completed_count":0,"count":0} ` | missing |
| issues.close, issues.create, issues.next, issues.read, issues.reopen, issues.repeat | ` /body/task_status ` | string ` "" ` | missing |
| auth.owner, auth.reader | ` /body/theme_id ` | integer ` 0 ` | missing |
| issues.close, issues.create, issues.next, issues.read, issues.reopen, issues.repeat, mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/time_stats ` | object ` {"human_time_estimate":null,"human_total_time_spent":null,"time_estimate":0,"total_time_spent":0} ` | missing |
| auth.owner, auth.reader | ` /body/twitter ` | string ` "<redacted>" ` | missing |
| auth.owner, auth.reader | ` /body/two_factor_enabled ` | boolean ` false ` | missing |
| issues.close, issues.create, issues.next, issues.read, issues.reopen, issues.repeat | ` /body/type ` | string ` "ISSUE" ` | missing |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/updated_at ` | string ` "<dynamic>" ` | missing |
| mr.close, mr.create, mr.read, mr.reopen, mr.repeat | ` /body/upvotes ` | integer ` 0 ` | missing |
| mr.read | ` /body/user ` | object ` {"can_merge":false} ` | missing |
| mr.close, mr.create, mr.reopen, mr.repeat | ` /body/user ` | object ` {"can_merge":true} ` | missing |
| mr.create, mr.read | ` /body/user_notes_count ` | integer ` 0 ` | missing |
| mr.close, mr.reopen, mr.repeat | ` /body/user_notes_count ` | integer ` 1 ` | missing |
| issues.read | ` /body/user_permissions ` | missing | object ` {"can_delete":false,"can_set_issue_metadata":true,"can_update":true} ` |
| issues.close, issues.create, issues.next, issues.reopen, issues.repeat | ` /body/user_permissions ` | missing | object ` {"can_delete":true,"can_set_issue_metadata":true,"can_update":true} ` |
| projects.allowed, projects.create, projects.read, projects.repeat | ` /body/warn_about_potentially_unwanted_characters ` | boolean ` true ` | missing |
| issues.close, issues.create, issues.next, issues.read, issues.reopen, issues.repeat | ` /body/web_url ` | string ` "<origin>/swap-lab/sample/-/work_items/<id>" ` | string ` "<origin>/swap-lab/sample/-/issues/<id>" ` |
| auth.owner, auth.reader | ` /body/work_information ` | null | missing |
| issues.page.3 | ` /headers/link/2 ` | missing | string ` "prev" ` |
| issues.page.3 | ` /headers/x-prev-page ` | string ` "" ` | string ` "2" ` |
