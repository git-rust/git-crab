# Link local diagnostic steps to the F01 REST inventory

Run offline with Python 3.11+ in a checkout containing the pinned CE 19.6.2 route
capture. Give the candidate **server** source SHA and binary digest independently of
the driver revision. Use the private directory of synthetic reports and a fresh output
path outside the source, scope and evidence trees.

```sh
python3 -B tests/compat/benchmark/selector_inventory.py \
  --scope "$SCOPE" --evidence "$REPORTS" --source-sha "$BUILD_SHA" \
  --binary-sha256 "$DIGEST" --out "$NEW_DIRECTORY"
python3 -B scripts/compat.py run compat.benchmark.test_selector_inventory
```

A successful run produces a deterministic index. It can include unmet obligations,
ambiguous feature support, failed local assertions and an unapproved F01 lock.
All six transfer and comparison legs stay blocked. Behavioral credit is always zero.

## Wiki driver revisions

The original wiki client and the rendering update in d68f1347 record the same
three denial probes in each of three phases. Both content digests are pinned.
A changed client must be reviewed before its steps can enter the index or case
proposals. Rebuild the selector index and its receipt after this update. Earlier
indexes keep their original interpretation under the driver that created them.

## Evidence accepted

The importer reads the files named below, plus optional versioned siblings such as
`users-fixed.json`. It validates the CE pin, candidate and driver pins, local-only
markers and stage. Repeated module, source and binary triples are rejected. A changed
source SHA **or** binary digest makes the run historical. Unrelated files are ignored.

| Files | How a route is linked |
| --- | --- |
| `users.json` | Exactly one W01 sidecar, `review.jsonl` or `user-routes.jsonl`. Verify the local plan and profile digests, then join each case and stage. |
| `content.json`, `reviews.json` | Cross-check the review with case routes and hashed profile. Match each stage or step. |
| `packages.json`, `releases.json` | Resolve each operation through its contract and compare with review IDs. A record without a release stage needs a single planned step. |
| `rest.json`, `rest-<label>.json` | [T02 repository reads](rest.md). Check the ten exact IDs, 55 ordered calls before restart and 55 after it. Validate the role, path or numeric ID, step, HTTP status and difference markers for each call. |
| `wiki.json` | The legacy report omitted driver cleanliness. Only the pinned implementation's saved detail and POST status fields contribute calls. A page count or search duration alone cannot. Keep the Git selector separate. |
| `projects.json`, `planning.json`, `pipelines.json`, `runner.json`, `effects.json`, `admin.json`, `oci.json` | Match unique step selectors to explicit REST IDs in `requested_routes`. Exclude non-HTTP queue counts and separately record extensions. |
| `oci-control.json` | The Distribution control carries no REST step bindings. Keep the file digest for provenance. |

T02 version 1 pins the ordered request and assertion plan. Unversioned reports
are accepted only from the reviewed driver revisions `da682601` and `af47d8ef`
and indexed as version 0. A missing response invalidates the batch. A received
response with a failed assertion remains a call marked `local_difference`.
Report metadata includes the number of such calls and `restart_unchanged`.
The driver compares full responses, so the restart can differ even when the
exported markers agree. T02 is optional so earlier indexes without these
reports keep their original bytes and absent module lists.

Use the same F01 plan when a driver supplies an inventory binding. A different
revision of the inventory compiler is allowed when it produced identical plan bytes.
No route parameters, wildcards or verbs are rewritten. The known Wiki search query
maps to its path and stays unknown if F01 has no exact ID.

## Interpretation

* `REST.csv` contains one row per F01 key. A current, unblocked HTTP observation
  takes precedence over historical calls, unresolved checks and declarations.
  A 404 is still a call. A blocked read with a numeric HTTP status remains blocked.
  Rows without evidence are unmapped. Cross-module overlap never adds REST keys.
* `observations.jsonl` preserves each step's evidence filename, selector, stage,
  current or historical classification, route and HTTP status where available.
  Failed, skipped and missing dependencies retain their state. There is no inferred
  success for an absent record.
* `summary.json` contains input and output digests, driver and build revisions, totals
  by domain, unknown IDs, extensions, missing modules and unexecuted obligations.
  Counts of steps and counts of unique REST keys describe different populations.

Keep all files private. The importer validates consistency of supplied diagnostics.
It cannot attest the original HTTP exchange or recompute a CE comparison.
