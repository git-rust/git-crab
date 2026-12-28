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

The output directory contains five deterministic files. Keep it private
until disclosure review. Verification rejects missing, extra or altered files.

* `summary.json` includes pins, lock and receipt, per-direction and per-domain
  counts, implementation and mapping counts by kind, execution status and
  independent decisions. Unsealed percentages are withheld across every view.
* `compat_report.md` lists the full intersection and each direction separately.
* `cases.csv` lists every behavioral key and the status per planned leg.
* `bindings.csv` maps each behavioral key to its driver case aliases.
* `blockers.csv` lists failed steps, missing gates and review blockers.

Resolve an evidence key locally using `publication.alias(value)` with the
original case ID, step, inventory kind or behavioral key. Free text and
payloads stay out of the report. Stable keys are pseudonyms. They do not
guarantee anonymity for predictable input values. Use synthetic data only.

Run the golden controls with
`python3 -B scripts/compat.py run compat.benchmark.test_publication --timeout 90`.
The mixed control has seven matches, one difference, one invalid reference
and one blocked case. It returns 70% confirmed, 80% resolved and 87.5%
agreement among resolved outcomes. These are fixture values.

Performance, transfer integrity, recovery, previous-run comparison and
a cross-client dashboard remain separate work. The exporter rejects
unsupported profiles and never infers readiness from absent metrics.
