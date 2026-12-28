# T03 local root reads and offline replay

Start with the [local currentUser report](graphql.md) and its original
scope. Use the same GitCrab binary, trusted source SHA, pinned GitLab FOSS
checkout, GraphQL.js 16.11.0 and Python 3.12. Record the SHA-256 digests of
the inventory report, scope lock and binary independently. The operator
supplies the source SHA. Keep all reports outside the source trees.

## Capture on a disposable candidate

Use an unprivileged Linux account with PostgreSQL 17 tools on `PATH` and
`PGSHAREDIR` set if needed. The command accepts no server URL. It creates
a private cluster on a Unix socket, one fixture owner and a loopback child
process in a temporary directory. It checks the binary on disk and through
`/proc`, verifies the account over REST and checks the new introspection
digest against the baseline. The HTTP client bypasses proxies, rejects
redirects and sends no credentials on anonymous requests.

```bash
set -eu
umask 077
unset BASE_URL FORGE_REPOS DATABASE_URL
b=tests/compat/benchmark
common=(
  --scope "$SCOPE_DIR" --scope-receipt "$SCOPE_SHA256"
  --ce-source "$CE_CHECKOUT" --graphql-module "$GRAPHQL_MODULE"
  --inventory "$T03_LOCAL" --inventory-receipt "$T03_LOCAL_SHA256"
  --source-sha "$SOURCE_SHA" --binary-sha256 "$BINARY_SHA256"
  --out "$OUT/t03-reads.json"
)
python3 -B "$b/graphql_reads.py" capture "${common[@]}" --binary "$FORGE_BIN" || test "$?" -eq 1
```

Save the printed `receipt` separately. Exit 0 means the local checks
matched. Exit 1 preserves observed differences, including missing fields.
Exit 2 indicates a blocked or incomplete run. Use a fresh output for
another capture.

## Replay without a database or server

```bash
python3 -B "$b/graphql_reads.py" replay "${common[@]}" --receipt "$READS_SHA256" || test "$?" -eq 1
python3 -B scripts/compat.py run compat.benchmark.test_graphql_reads --timeout 90
```

Replay rebuilds the [queue](graphql_plan.md), validates the same fixed
queries against the CE source schema, checks the external receipt and
recomputes every classification, counter and pending ID. Replay preserves
the capture exit code. The receipt covers the current driver digest,
ordered query and request digests, roles, data state, candidate and source
pins. The report holds normalized value digests and classified errors
with redacted paths. It omits response bodies and credentials.

## Interpret the results

Nine pinned operations exercise frecent groups and projects, Gitpod,
artifact settings, token permissions, user callouts, personal snippet
permissions, Runner platforms and Runner tags. Six additional root
queries check metadata, design management, query complexity, restricted
visibility levels, SPDX licenses and work item icons. Metadata checks
the advertised CE version, revision, edition and plan. The permissions
check uses the same nine canonical entries as the
[server test](../../server/personal_access_tokens.rs). Each request uses
an empty variable map. No mutation, subscription or Apollo document runs.

Each of the 15 queries runs once as the owner and once anonymously.
A valid anonymous artifact settings denial needs the expected error path.
An unknown field requires the exact root in a GraphQL error and absence
from the candidate schema. Other malformed responses, partial data and
wrong identities remain differences. The original two `currentUser`
requests and their failures count separately from these 30 reads.
Setup, REST and introspection do not enter the GraphQL request count.

The queue now has 981 operation IDs and 939 root IDs without an attempt.
Root probes never consume a source operation ID. A requested field can
still be missing or denied. The two captures use separate fresh fixtures.
They provide no paired comparison, no behavioral passes and no transfer
evidence. All six required legs remain blocked.
