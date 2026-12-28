# W11 instance administration

[admin_local.py](admin_local.py) extends the [E8 administration control](../../../tools/e8/administration.sh)
on a disposable GitCrab instance. It reads pinned GitLab FOSS CE 19.6.2
sources offline, then exercises the candidate. A CE server and all transfer
legs remain unverified. Local data and source checks grant zero paired passes.

## Reproduce

Use a non-root Linux worker, Python 3.12, Git, the PostgreSQL 17 tools, a
short private TMPDIR with 655 MiB free, the GitCrab build record and a CE
checkout at `1d622aeef067af01274e9569ac3760c8c15c7e1d`. Unset BASE_URL,
DATABASE_URL and FORGE_REPOS. The driver accepts no existing server or
database endpoint. Give it a new output file outside both checkouts.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_admin_local --timeout 90
python3 -B tests/compat/benchmark/admin_local.py \
    --binary "$bin" --binary-sha256 "$known_sha256" --source-sha "$build_commit" \
    --ce-source "$ce" --out "$work/new-admin.json"
```

The driver verifies the executable digest before provisioning and on each
running server. The source commit is a declaration from the build. The
[temporary server helpers](../../smoke.py) create a new socket-only cluster.
The driver checks the data directory and disabled TCP listeners before
creating users. GitCrab listens on loopback. A CLI grant to the synthetic
operator is revoked in each phase before shutdown.

## Read the evidence

Each HTTP response has one selector, method and route template, and status.
The report lists each requested [F01 route](inventory.py) once. Health probes
and candidate-only administrative routes have a null route and a separate
extension name. Execution counts include denials. They measure exercised
requests only. A source route or an HTTP response cannot prove CE parity.

* `initial.overview` and `restart.overview` check health, database and storage
  readiness, version metadata, a worker queue summary and four denied admin
  reads plus a denied settings update. The advertised revision describes the
  API target. The build revision is separate.
* `initial.settings` writes a zero personal-project quota and disables group
  creation for new accounts. A replay must create no duplicate audit entry.
  An invalid mixed update must return 400 and change neither field. After
  restart the policy and its single audit event must survive.
* The existing member can create a group and a project. A later CLI account
  inherits both restrictions. After restart the operator allows that account
  one project. Its first creation succeeds and the second is refused.
* `counts` checks all eleven string counters on empty and populated fixtures.
  A project, group, issue, note and milestone each add one. Blocking and
  unblocking the synthetic account change the active count and preserve the
  total. Restart preserves all counts. The final project increases the project
  count only.
* `initial.creation` and `group_default` cover [#794](https://github.com/git-rust/git-crab/issues/794)
  and its write and inheritance controls. The developer value is 2. A new
  group without an override should expose the developer level.
* `controls.theme_put` covers [#838](https://github.com/git-rust/git-crab/issues/838).
  Each of two requests per phase tries theme 2. Readback checks both REST and
  PostgreSQL. Rejection of theme 0 stays inconclusive when the valid positive
  control fails.

The report includes line anchors and digests for eight CE source, schema and
RSpec files. The statistics schema supplies required names. The entity and
RSpec `count.to_s` supply types, since some schema property names have a
trailing apostrophe. CE uses approximate counters. A future paired fixture must
repeat the source spec's ANALYZE step and account for CE's built-in users.

Exit 0 means the selected local controls matched. Exit 1 means the run
finished with tracked differences listed by issue number. Exit 2 means a lab
failure, unavailable prerequisite, unexpected result or interrupted run.
Inspect the last stage, attempted steps and failure class. No raw user data,
tokens, admin settings or response bodies are retained.

The residual list remains open. Signup, moderation beyond reversible blocking,
administrative jobs beyond the queue summary, maintenance, project and group
analytics, activity time windows, optional services and unassigned CE sources
require further selectors. This control does not claim zero outstanding keys.
