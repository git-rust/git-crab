# R00 workload key audit

This offline check addresses the inventory part of [#888](https://github.com/git-rust/git-crab/issues/888).
It preserves every F01 `(kind,id)` including the 21 capability gaps, source declarations, page entries and both assigned and unassigned E8 contracts. A call to an endpoint on one engine supplies local selector evidence. A successful response, an error response and a reproduced bug all count as calls. None grants parity.

## Run on retained evidence

Use an unmodified CE checkout at `1d622aeef067af01274e9569ac3760c8c15c7e1d` (FOSS 19.6.2) with local blobs, the pinned E8 TSV, the F01 lock directory, a [selector index](selector_inventory.md) and its original diagnostic files. Supply the SHA-256 receipts for `scope.lock.json` and the selector `summary.json` from independent retention. Keep the requested candidate revision and binary hash independent too. Never regenerate expected receipts from the inputs under audit. The receipts identify trusted snapshots. They cannot establish who reviewed them.

```sh
python3 -B tests/compat/benchmark/coverage_audit.py \
  --scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" \
  --ce-source "$CE" --e8 "$E8_TSV" \
  --selectors "$SELECTORS" --selector-receipt "$SELECTOR_RECEIPT" \
  --evidence "$DIAGNOSTICS" \
  --source-sha "$CANDIDATE_SHA" --binary-sha256 "$BINARY_SHA256" \
  --out "$NEW_PRIVATE_DIRECTORY"
```

Include `--reviews "$REVIEW_FILE"` if used when freezing F01. The review file digest must be part of the retained lock. Choose a new private location outside the project, CE source and evidence directories. Allow space in the system temporary directory for a fresh scope and audit. No application services, Docker or network access are needed.

1. Recompile F01 from the CE Git tree, E8 export and fixtures. Compare every lock field except the checkout revision under which the compiler runs. The compiler source digests must match. Report the original compiler revision and requested server revision separately.
2. Copy only the exact report files, controls and sidecars named by the retained index into a temporary snapshot. Other runs can coexist in the evidence directory. Reproduce the entire index from those verified bytes and compare all three outputs byte for byte.
3. Validate client and driver types for profiled diagnostics with the ledger step planner. Match exact REST verbs and templates. Direct HTTP, legacy wiki HTTP and curl diagnostics remain distinguishable. Runner protocol requests supply REST evidence only. A Distribution control cannot populate OCI. Explicit fallback markers invalidate diagnostic inputs. Trust still depends on the retained driver reports. This check cannot prove the absence of an unreported fallback.
4. Use only registered calls marked current by the index and matching both requested build pins. A missing, historical, blocked or declaration-only observation cannot fill a module. Unknown declarations remain visible in the summary. A GraphQL source document leaves wire evidence outstanding. A document mentioning `@client` also needs separate Apollo evidence. Such source mentions can span multiple operations in a file.
5. For a reviewed F01 exclusion, verify the approved `EE-only` disposition, issue reference and exact nonblank line in the pinned CE blob. Save the line digest. A missing, unreviewed or contradictory exclusion fails. The current REST selector index requires all 1,544 routes, so REST exclusions are unsupported and fail closed. Links, metadata and support entries do not grant execution credit.

## Read the result

`coverage.jsonl` contains one row per F01 key in canonical order. Each `local_http` reference includes the report, client, case, step and one-based line in the retained `observations.jsonl`. Check the recorded digests before following references. E8 assignment and local HTTP activity are independent dimensions. `summary.json` keeps counts by kind and E8 assignment, outstanding reasons, empty module names and observed step counts. Reasons can overlap. `index_counts` describes the frozen index, while `local_http_keys` and `current_steps` additionally require the requested server pins. Keep both files private.

For [T02](rest.md), `t02-http` identifies direct repository reads. Case names preserve the role and path or numeric ID selection. Step names start with `initial.` or `reloaded.`. Any current call with a failed assertion adds the `local_difference` blocker to that route. Historical calls cannot add a current blocker or fill a module. Restarting one server supplies no restored-read or paired evidence. These selectors carry no F01 case votes.

Exit 1 means the audit completed and R00 remains blocked. Exit 2 indicates invalid inputs or an output error. This first adapter consumes only single-engine REST diagnostics. It has no successful release path. It leaves all paired legs, restored reads, new writes, non-REST clients and composed journeys unverified. A named profile case alone cannot prove role, data, client and leg coverage. Use the paired ledger and scoring gates for behavioral results.

## Controls

```sh
python3 -B scripts/compat.py run compat.benchmark.test_coverage_audit --timeout 90
```

The focused tests include a real-shaped current REST call, a pinned exclusion with a valid source line, changed receipts, a rehashed omission, an orphan selector, a historical binary, an empty shard, a substituted client, an invalid line and GraphQL documents without wire evidence.

For a negative replay, change only `--binary-sha256` to a different valid digest and use a fresh output directory. Previously current steps become historical. No module can be populated from them. Changing the retained scope receipt instead must produce exit 2.
