# R00 contributor GraphQL checks

Use [the contributor prerequisites](contributor.md), an [F01 lock](inventory.md)
and the pinned GitLab FOSS CE 19.6.2 checkout. This local driver adds a
read-only callback to the existing contributor run. It uses its two synthetic
users, PostgreSQL cluster, three server processes and private project. There is
no second seed and no option to provide a server address.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_journey_graphql --timeout 90
driver=tests/compat/benchmark/journey_graphql_local.py
args=(--binary "$bin" --binary-sha256 "$known_sha256" --source-sha "$build_commit"
      --ce-source "$ce" --scope "$scope" --lfs)
python3 -B "$driver" "${args[@]}" --out "$work/graphql.json"
rc=0
python3 -B "$driver" "${args[@]}" --fault wrong-issue \
    --out "$work/graphql-control.json" || rc=$?
test "$rc" = 1
python3 -B - "$work/graphql-control.json" <<'PY'
import json, sys
with open(sys.argv[1]) as source:
    report = json.load(source)
key = "reloaded.developer.R00Project"
if (report.get("failure") != {"owner": "W04", "step": key}
        or report["graphql"]["different"] != [key]
        or report["graphql"]["observed"] != 23):
    raise SystemExit("unexpected control result")
PY
```

The owner and developer each make three POST requests to `/api/graphql` at
four checkpoints. They read the merged result, the restarted project, the
project after membership removal, and the same state after a second restart.
The removed contributor must still see their own account. The project key
must be present and null, without GraphQL errors. The owner must retain access.

* `currentUser` resolves the pinned CE User fragment and compares its ID and
  username with the REST actor. Other selected fields receive shape checks.
* `mergeRequestId` checks the same project and review IDs, the single
  contributor commit, the changed file count and a valid preparation time.
* `R00Project` is a synthetic query. It checks the issue, merge request,
  authors, source and destination branches, project path and nested project.
  The negative control substitutes the unrelated issue IID on the developer's
  first post-restart read. The REST sequence and Git work remain unchanged.

The allowlist contains two upstream operations and one additional query.
All three must be directive-free after resolving the single import. Apollo
client state is outside the profile. The driver records the requested document
and payload digests, selectors and differences separately from REST, without
raw responses, credentials or independent component votes.

Exit codes are 0 for a local match, 1 for a difference and 2 for a blocked run.
The helper checks the executable digest. The source commit remains a declaration.
These diagnostics do not execute the CE server, a browser or a swap leg.
