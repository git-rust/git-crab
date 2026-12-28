# T01. Inherited Developer writes on a local GitCrab

This translates the four [pinned RSpec examples and their IDs](rspec_inherited.md)
to local REST calls. GitLab FOSS 19.6.2 defaults to public groups and projects
in `qa/qa/resource/group.rb` and `qa/qa/resource/project.rb`. The QA group
membership helper gives the Developer role by default. The inherited direction
expects a 201 for both file creation and a commit. The opposite direction
expects a 403 with the specific RSpec text for each operation.

## Run

Use an unprivileged Linux process, Python 3.12, Git, PostgreSQL 17 tools on
`PATH` and at least 750 MiB free in the temporary filesystem. Provide an
existing F01 scope, a trusted local server build, the build's full source SHA
and its independently recorded SHA-256 digest. Choose a new output file
outside the source and scope trees. Unset `BASE_URL`, `DATABASE_URL` and
`FORGE_REPOS`.

```sh
python3 -B tests/compat/benchmark/rspec_inherited_local.py \
  --scope "$SCOPE_DIR" --binary "$FORGE_BIN" --source-sha "$SOURCE_SHA" \
  --binary-sha256 "$BINARY_SHA256" --out "$OUT/inherited-local.json"
python3 -B scripts/compat.py run compat.benchmark.test_rspec_inherited_local --timeout 90
```

The driver verifies the build digest before launch and via the running
process after each start. The operator supplies its source SHA. The report
separately records the F01 version and approval status, the pinned CE blob
and the driver digest. The disposable cluster uses a Unix socket and the API
uses only the local child process on loopback. Account credentials remain in
memory and temporary fixture storage.

## Checks and boundaries

A fixture owner creates parent and subgroup projects with a README and
builds disabled. Two synthetic Developers have only one direct group grant
each. The driver checks their effective memberships and the absence of direct
project grants. Both requests per direction use the same project with distinct
fresh branches from `main`.

Before each POST the same Developer reads the project and its main branch by
both numeric ID and URL-encoded path. Each pair must return 200 and identify
the expected public project and Git head. The driver records these reads
independently of the write response. It checks allowed branch contents and
commit IDs against Git, absence of rejected branches and an unchanged main.
After replacing the process at the same port, it rechecks the memberships,
branch map and file contents.

The verdict checks both identifiers and both readbacks on every example.
A complete 404 on an expected denial remains a difference. Missing evidence
in a later example blocks the run even if an earlier response differed.
HTTP statuses must be integers and observations must be booleans. A denial
flag cannot turn a recorded short error message into the required text.

Exit 0 means `local_match`, 1 means `difference` and 2 means `blocked` for a
fixture or execution failure. Only response classifications and checks are
recorded. This single-product experiment does not execute the Ruby client,
start CE, perform DB Swap, test the two push examples or grant paired credit.
