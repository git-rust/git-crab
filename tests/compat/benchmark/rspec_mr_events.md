# T01. Pushes to an open merge request

This local GitCrab diagnostic translates ten of the [13 pinned QA examples](rspec_mr_pipelines.md)
to real Git smart HTTP pushes. It uses the original YAML and the
[project setting request](rspec_ci_settings.md). The initial commits use a
separate branch per example under a single private owner project.

| Workflow | Initial branch before opening the MR | Push to open MR on default settings | Push to open MR with skip enabled |
| --- | --- | --- | --- |
| No workflow rules | Push | Push | MR |
| Both | Push | Push and MR | MR |
| MR only | None | MR | MR |
| Branch only | Push | Push | None |
| Invalid YAML | Failed push | Failed push and MR | Failed MR |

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
completed automatic request. For a valid configuration each pipeline
needs exactly one pending test job and no other jobs. A branch-only
workflow with skipping enabled requires a committed push receipt and
an explicit workflow rejection for its empty result. A missing attempt, timeout, unrecognized
error or unexpected execution blocks verification. The local scheduler
prunes finished attempts after five minutes, so readback must happen in
the same short run. Reports retain classifications and hashes only for
scheduler decisions, excluding raw messages and credentials.

## Invalid configuration

The examples included at lines 205 and 213 use the same malformed YAML.
Check the first failed branch pipeline against the push receipt and
read its detail before opening the MR. A failed pipeline must have zero
jobs and the exact parser diagnostic in storage and in both REST error
fields. Check every returned pipeline again at MR creation, on the next
push and after restart. The report stores classification flags in the
SQL snapshot digest and a separate digest of ordered REST identity fields.
It never stores the response bodies.

A completed scheduler request with that exact error but no pipeline ID
is evidence of rejection. The QA examples expect an MR pipeline, so this
is a difference even when the error is correct. The disabled setting
should keep the failed push alongside the MR. The enabled setting may
suppress that push but must still create a failed MR pipeline. A generic
error, an incomplete request or a missing push receipt cannot explain
an empty list.

Exit 0 means `local_match`, 1 means `difference`, and 2 means `blocked`.
No paired or transfer credit is awarded. The three mergeability examples
depend on the separate mandatory-success setting and remain outside
this profile. Explicit job
rules and legacy filters require separate cases from the
[CE processable spec](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/lib/gitlab/ci/config/entry/processable_spec.rb#L289-361).

## Draft the ten F01 bindings

Use the original unapproved scope and the exact report from the local
run. Record its SHA-256 receipt independently before replay. Supply the
matching E8 export, review log and F06 profile. The command below writes
a separate draft directory and then verifies its bytes.

```bash
b=tests/compat/benchmark
inputs=(
  --scope "$SCOPE_DIR" --scope-receipt "$SCOPE_SHA256" --ce-source "$CE_CHECKOUT"
  --reviews "$REVIEWS" --profile "$PROFILE" --profile-receipt "$PROFILE_SHA256"
  --e8 "$E8_EXPORT" --source-sha "$SOURCE_SHA" --binary-sha256 "$BINARY_SHA256"
  --capture "$OUT/mr-events.json" --receipt "$CAPTURE_SHA256" --out "$OUT/mr-draft"
)
python3 -B "$b/qa_mr_bindings.py" write "${inputs[@]}"
python3 -B "$b/qa_mr_bindings.py" verify "${inputs[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_qa_mr_bindings --timeout 90
```

The [replay](qa_mr_bindings.py) rebuilds the inventory and the private Git
history, including the first push and the update of every branch. It
expects one fresh project with MR numbers starting at one. It checks both
settings APIs and reconstructs SQL and ordered REST digests from the
reported pipeline IDs and sources. Each opening must retain the initial
push when present. Each update must survive restart unchanged. Reused
pipeline IDs, unrecognized scheduler results, changed commits and
missing readbacks block the draft.

Exit 0 confirms reproducible bindings. Check the separate list of
differences, including any missing MR pipeline with an observed YAML
rejection. Exit 2 indicates invalid or incomplete evidence. The ten
translations schedule seven steps on each of six legs. Their original
RSpec definition and inclusion lines are kept separately. This does not
execute the QA bundle, approve the scope or award behavioral credit.
