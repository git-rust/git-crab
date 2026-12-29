# Rebuild the HTTP contract report

This first R01 exporter accepts only HTTP behavior profiles from the
[contract driver](ledger.md). It rebuilds the [comparison](oracle.md) and
[score](scoring.md) from observations on each invocation. It does not import
saved pass flags, mix builds or authorize a release.

Keep three independently obtained inputs available to the verifier.

* The immutable F01 scope directory includes the inventory and lock.
* The pre-run rules file matches the HTTP case IDs and ordered steps.
  Before testing retain `scoring.digest([run, rules])` outside the bundle.
  This version accepts self-contained HTTP policies. Policies requiring
  external origin aliases or transactional probes need an additional adapter.
* The [verified ledger](ledger.md) has a separate receipt retained at capture.
  Verify the source build and provenance independently before accepting either
  digest. A self-supplied receipt does not authenticate a run.

```bash
inputs=(--ledger "$private_ledger" --receipt "$trusted_receipt"
        --scope "$scope_dir" --rules "$rules_json" --lock "$trusted_lock"
        --out "$fresh_output")
python3 -B tests/compat/benchmark/publication.py write "${inputs[@]}"
python3 -B tests/compat/benchmark/publication.py verify "${inputs[@]}"
```

Exit 0 means the locked HTTP profile matched and all output files reproduce.
Exit 1 means a reproducible report is provisional, incomplete or divergent.
Exit 2 means invalid inputs, an existing write destination or an inconsistent
export. Never interpret these process codes as release approval. A boot
refusal needs explicit blocked observations for both sides as applicable.

The HTTP-only output contains seven deterministic files. Keep it private
until disclosure review. Verification rejects missing, extra or altered files.

* `summary.json` includes pins, lock and receipt, per-direction and per-domain
  counts, implementation and mapping counts by kind, execution status and
  independent decisions. Unsealed percentages are withheld across every view.
* `compat_report.md` lists the full intersection and each direction separately.
* `cases.csv` lists every behavioral key and the status per planned leg.
* `bindings.csv` maps each behavioral key to its driver case aliases.
* `blockers.csv` lists failed steps, missing gates and review blockers.
* `differences.csv` traces first failures and incomplete attempts to both artifacts.
* `details.html` groups those diagnostics by outcome for offline review.

Resolve an evidence key locally using `publication.alias(value)` with the
original case ID, step, inventory kind or behavioral key. Free text and
payloads stay out of the report. Stable keys are pseudonyms. They do not
guarantee anonymity for predictable input values. Use synthetic data only.

Run the golden controls with
`python3 -B scripts/compat.py run compat.benchmark.test_publication --timeout 90`.
The mixed control has seven matches, one difference, one invalid reference
and one blocked case. It returns 70% confirmed, 80% resolved and 87.5%
agreement among resolved outcomes. These are fixture values.

Capacity, transfer integrity, recovery and
a cross-client dashboard remain separate work. The exporter rejects
unsupported profiles and never infers readiness from absent metrics.

## Attach serial performance evidence

Add `--serial "$SERIES" --serial-lock "$PRECOMMIT" --serial-receipt "$TRIAL_RECEIPT"`
to both commands above. Keep the two SHA-256 values independently of the files.
HTTP-only reports retain their original CLI and identify missing performance data.
The additional input has exactly three fields.

1. Before the workload, prepare a [P02 plan](budgets.md) for each of A, B and C.
   Use the HTTP run's machine and fixture SHA-256 for the host and fixture entries.
   A and B compare the CE image to the GitCrab binary. C compares the GitCrab
   binary to the CE image. Record the corresponding digests as baseline and
   candidate, including the reversed order for C. Keep the plans as a dictionary
   keyed by leg. Store `serial_report.pin(run, plans)` in a trusted pre-run log.
2. Run the predeclared alternating trials. Results must have every leg. Supply
   the complete P02 trial list, or an explicit blocked object such as
   `{"blocked":"transfer_failed"}` if no valid series was possible. The other
   accepted reasons are `setup_failed`, `reference_unavailable`, `not_run` and
   `missing_samples`. A partial list is invalid. Never omit failed attempts.
3. Save `ledger.encode(dict(plans=plans, lock=precommit, results=results))`
   to the series file and record `ledger.digest` of those exact bytes in a
   separate trusted log when collecting the measurements. The verifier
   reconstructs the canonical JSON before checking the digest.

The export adds performance.csv and includes the same observations in the
Markdown and JSON summaries. Each leg retains paired medians, changes,
confidence intervals, worse trial counts and budget blockers. Exit 1 also
covers a missed serial budget or an explicitly blocked leg. Exit 2 covers
malformed, incomplete or stale evidence. A successful serial decision grants
no capacity or release approval. A failed transfer must also be represented
as blocked behavior in its own ledger. These flags never award behavioral
credit. See test_publication.py for a complete synthetic example.

## Historical comparison

Supply a complete second set of HTTP inputs to both write and verify.

```sh
--previous-ledger "$OLD_LEDGER" --previous-receipt "$OLD_RECEIPT" \
--previous-scope "$OLD_SCOPE" --previous-rules "$OLD_RULES" --previous-lock "$OLD_LOCK"
```

The previous run is independently verified against its own rules, inventory,
receipt and lock. A reused run ID or receipt is invalid. The report compares
the union of stable behavioral keys. The candidate binary and GitCrab revision
may change. CE, driver revision, runtime, clock, host, configuration, seed and
fixture must agree for a comparable context. A provisional run is incomparable.
The definition for a key binds its exact cases, steps, clients, policies and
source rows. Changes here produce changed_scope. Added and removed keys remain
visible even when a whole client or module disappears.

The historical receipt, build, revision and transition counts appear in
summary.json. Inspect history.csv for the old and current statuses and
definition hashes. A current match resolves an earlier difference only when
the definitions and contexts agree. A missing or unresolved result cannot
supply a pass. No earlier vote enters the current numerator or denominator.
With historical flags, exit 0 also requires a nonempty unchanged scope with
only still_matching or resolved transitions. Scope changes require review
even when every current check passes. This comparison covers HTTP behavior.
Serial performance needs its own pinned alternating before-and-after trials.

## Inspect a failed HTTP attempt

Open `details.html` offline or read `differences.csv`. The current verified ledger supplies both
views. A failed comparison contributes the first step reported by the same oracle used for scoring.
A blocked attempt can have multiple rows for missing sides or steps. Mixed attempts have a separate
aggregate marker. A bad reference remains an invalid oracle. An empty table cannot certify coverage.
Global scope and release blockers stay in `blockers.csv`. Counts in these files may overlap.

Join the outcome and case keys to `bindings.csv`. For a private rerun, use the locked profile and
match the case and step with `publication.alias(case_id)` and `publication.alias(step_id)`.
The selector is the same alias function applied to
`[profile_sha256, case_id, leg, attempt, step_id]` with JSON null for absent parts.
The ordinal attempt and direction must match. Compare the reference and candidate SHA-256 values
to their separate `artifact_sha256` entries in the sealed ledger, removing the literal `sha256-`
prefix. Each digest includes the run and event identity. Comparing the digests directly cannot
establish equality of responses. A missing artifact is explicitly unavailable.

Only fixed vocabulary is shown for roles, owners, clients, reasons and field families.
Nested field names remain masked. The path key identifies the sanitized oracle path.
No arbitrary driver strings, URLs or response values are included. These diagnostics locate a
failed check. They do not assign a root cause or issue number without independent evidence.

## Audit all exported views offline

Run the five synthetic controls from the repository root.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_publication_export --timeout 90
```

The test builds temporary sealed inputs from `test_publication_export.py`. Each
run has four client cases across three behavioral keys, two planned legs and
a single read per side. The two W02 clients share one key. D01 exercises a
public data domain. The third domain has a private label. All views use the
same public domain codes, including D01 through D07. Regenerate older JSON and
Markdown views that used aliases for these codes before verifying them again.

| Input | Matched | Different | Unresolved | Exit |
| --- | ---: | ---: | ---: | ---: |
| Passing HTTP, history and serial series | 3 | 0 | 0 | 0 |
| Divergence, invalid reference and blocked leg | 1 | 1 | 1 | 1 |
| Candidate startup refused | 0 | 0 | 3 | 1 |
| Serial C blocked with matching HTTP checks | 3 | 0 | 0 | 1 |
| Changed observation after sealing | — | — | — | 2 |

The reader recomputes counts and percentages from CSV without calling the
scorer or renderer. In the mixed case the confirmed, resolved and conditional
agreement values are 33.33%, 66.66% and 50%. The reader compares the JSON,
Markdown, HTML diagnostic fields and counts, historical transitions, serial
metrics and actual `write` and `verify` process results. A changed observation
invalidates an existing report and prevents a fresh export.

Synthetic email, phone, bearer, cookie and private label values must occur in
the sealed inputs and stay out of all nine exported files and CLI output.
The negative controls inject a leak and independently alter each file and the
exit status. This covers the HTTP exporter and its two optional supplements.
The controls use no live service and supply no compatibility or release vote.

### Review root causes without changing the score

[report_triage.py](report_triage.py) rebuilds the HTTP comparison from the
same five trusted inputs as the exporter. It never uses an edited CSV as
evidence. Keep the review and its outputs outside the checkout, inventory
and sealed ledger. Start a new review for each run.

```bash
tool=tests/compat/benchmark/report_triage.py
evidence=(--ledger "$private_ledger" --receipt "$trusted_receipt"
          --scope "$scope_dir" --rules "$rules_json" --lock "$trusted_lock")
python3 -B "$tool" template "${evidence[@]}" --out "$review"
```

Join each review entry to the original `differences.csv` using the
selector and row order. The entry ID covers the ledger receipt, rules lock
and all diagnostic columns. Preserve IDs and order. To record a diagnosis
verified independently, fill in both `component` and `cause`. Components
are `product`, `client`, `harness` and `environment`. Choose a cause from
`CAUSES` in the tool. Where applicable enter an existing GitCrab issue
number and a SQLSTATE or Rails class from `CLASSES`. Confirm the issue
and the class from the private evidence before entering them. Offline
verification checks structure and provenance, and cannot confirm the
existence of a remote issue or establish causation.

For a cascade set only `parent` to the ID of a directly reviewed root.
Leave all four classification fields null on dependent rows. An unreviewed
row also keeps `parent` null and stays visible as unclassified. Never paste
logs, SQL, messages or URLs. Retain the SHA-256 of the completed private
review independently as `trusted_review`.

```bash
reviewed=(--review "$review" --review-receipt "$trusted_review" --out "$new_triage_dir")
python3 -B "$tool" write "${evidence[@]}" "${reviewed[@]}"
python3 -B "$tool" verify "${evidence[@]}" "${reviewed[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_report_triage
```

`triage.csv` and `triage.json` retain the first step, role, owner,
direction, field, original artifact digests and rerun selector for every
diagnostic. Resolve the selector against the private profile as described
above. Each row inherits its root diagnosis only. Groups cannot remove
blocked attempts or change scores. Template creation returns 0. Write and
verify return 0 for HTTP compatibility, 1 for a reproducible nonpassing
result and 2 for invalid evidence. None of these commands approves a release.

### Check the run identity

`summary.json` includes a `provenance` object. The Markdown report lists
the same keys under Run and environment. The driver is the HTTP contract
driver accepted by this publisher. Compare the driver revision and image,
machine, configuration, fixture and plan digests with the sealed run.
The run ID, runtime, clock and fixture seed use `publication.alias` to keep
private labels out of both views. Look them up using the original input
values. Rebuild previous exports with the updated publisher before comparing
file receipts. A shared environment digest alone gives no compatibility credit.

See the [combined HTTP and direct DB Swap checks](joined_report.md) for a build-specific review.
