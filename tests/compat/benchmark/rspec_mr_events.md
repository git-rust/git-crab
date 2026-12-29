# T01. Pushes to an open merge request

This local GitCrab diagnostic translates eight of the [13 pinned QA examples](rspec_mr_pipelines.md)
to real Git smart HTTP pushes. It uses the original YAML and the
[project setting request](rspec_ci_settings.md). The initial commits use a
separate branch per example under a single private owner project.

| Workflow | Initial branch before opening the MR | Push to open MR on default settings | Push to open MR with skip enabled |
| --- | --- | --- | --- |
| No workflow rules | Push | Push | MR |
| Both | Push | Push and MR | MR |
| MR only | None | MR | MR |
| Branch only | Push | Push | None |

Push means `push`. MR means `merge_request_event`. The assertions distinguish
the first push, which precedes opening the MR, from the update on an open MR.
The commit that opens the MR retains any initial branch pipeline. The
setting applies to subsequent pushes on a matching source branch.

## Run

Follow the [Linux server prerequisites](rspec_inherited_local.md) with one
disposable PostgreSQL 17 cluster and a fresh output file. Use only a
trusted local build and the pinned CE source. The program accepts no URL.
It creates one disposable owner and no runner, checks for registered
runners and started jobs and never calls job execution or claim endpoints.
Synthetic pending jobs are discarded with the temporary database.

```sh
python3 -B tests/compat/benchmark/rspec_mr_events.py \
  --scope "$SCOPE_DIR" --ce-source "$CE_CHECKOUT" --binary "$FORGE_BIN" \
  --source-sha "$SOURCE_SHA" --binary-sha256 "$BINARY_SHA256" \
  --out "$OUT/mr-events.json"
python3 -B scripts/compat.py run compat.benchmark.test_rspec_mr_events --timeout 90
```

The owner reads both GraphQL and REST settings. Missing support blocks
dependent examples. The default profile can still supply observations,
with no passing status when its setting is unverifiable. After switching
the setting the driver records each enabled example separately. It
restarts the same build and checks the enabled value, MR tips, API
responses and stored pipeline identities again.

A query by exact SHA must agree with local SQL on the ordered ID, IID,
project, SHA, source, ref and status. A pushed pipeline must reference the
matching push receipt. An MR pipeline must reference the same MR and
completed automatic request. Each resulting pipeline has one pending
test job. A zero result requires a committed push receipt and an explicit
completed workflow rejection. A missing attempt, timeout, unrecognized
error or unexpected execution blocks verification. The local scheduler
prunes finished attempts after five minutes, so readback must happen in
the same short run. Reports retain classifications and hashes only for
scheduler decisions, excluding raw messages and credentials.

Exit 0 means `local_match`, 1 means `difference`, and 2 means `blocked`.
No paired or transfer credit is awarded. The three mergeability examples
depend on the separate mandatory-success setting. Both invalid YAML
examples need assertions for failed pipeline records and configuration
errors. These five examples remain outside this profile. Explicit job
rules and legacy filters require separate cases from the
[CE processable spec](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/lib/gitlab/ci/config/entry/processable_spec.rb#L289-361).
