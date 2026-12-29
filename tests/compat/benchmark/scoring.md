# Recompute the behavioral score

Run the offline controls from the repository root.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_scoring --timeout 90
python3 -B scripts/compat.py run compat.benchmark.test_evidence_pipeline --timeout 90
```

The tests use synthetic observations, including a positive control for every
decision. They make no claim about a running GitCrab or GitLab server.

The [pipeline test](test_evidence_pipeline.py) freezes one synthetic contract,
imports 36 observations across six legs, verifies the receipt and recomputes
one outcome. It covers a changed author in B alongside a blocked read in C,
a failed reference, an edited total and a scope with no fixture. Matching
behavior alone cannot approve a release.

## Inputs and trust boundary

Use one verified F02 ledger for one build and profile. Before collecting events,
freeze the F01 inventory, profile, build and scoring rules. Keep
`scoring.digest([run, rules])` outside the bundle. This covers the inventory,
scope and profile through the hashes in `run`. Retain the ledger receipt
independently when sealing the evidence. Never recreate these trusted digests
from a submission during review.

Each profile case has one rule. The key is its exact transport case ID. For
example, two clients may have distinct case IDs and both require the same
outcome `issue.create`.

```python
rules = {
    "issue.create.rest": {
        "outcome": "issue.create",
        "attempts": 2,
        "purpose": "behavior",
        "policy": rest_policy,
    },
    "issue.create.browser": {
        "outcome": "issue.create",
        "attempts": 1,
        "purpose": "behavior",
        "policy": browser_policy,
    },
}
```

A policy lists all assertion steps in profile order. Use a trusted in-process
comparator with the F05 `compare_events` signature. Bind each case to its
reviewed policy and any required transaction probes and origins. Keep raw
evidence and diagnostics in private storage. A caller that has integrated
F02 and F05 can use this interface.

```python
verified = ledger.verify(private_directory, trusted_receipt)
report = scoring.recompute(
    verified, rules, compare_events, lock_sha256=trusted_lock,
    inventory=inventory_rows, expected=previous_report,
)
```

Supply F01 rows in their original order. The scorer rechecks their digest
and per-kind counts. Omit `expected` for the first computation. A supplied
report must reproduce in canonical JSON, including integer types and every
blocker. No supplied counters, booleans or percentages enter the calculation.

This library relies on the caller for artifact authentication, provenance,
versioned comparators and verified service thresholds. F05's HTTP comparator
alone cannot verify checkpoint integrity or performance. Leave those gates
missing until dedicated comparators can validate the raw records. A Python
return value alone has no authority to publish or approve a release.

## Units of account

- `review[kind]` counts applicable source or contract entries, reviewed
  implementation dispositions and complete test mappings. Linked and support
  records stay in the inventory without additional votes. Each mapping must
  cover every advertised role × client × data state × leg. Unreviewed scope,
  incomplete bindings or missing inventory keep all decisions provisional.
  This version accepts no silent exclusions.
- `execution` counts planned observation slots by state. Each attempt needs
  both reference and candidate for every step. The scorer synthesizes a
  missing slot when diagnosing an incomplete stream. A failed ledger
  verification must still stop publication.
- `outcomes` groups behavior by `[outcome, role, config, data_state]`.
  Every planned client, alias, step, leg and attempt is mandatory. Their
  conjunction contributes a single vote. A matching and differing repeat of
  the same case and leg is flaky. A confirmed difference takes precedence over
  a blocker on another leg. `blockers` retains both causes. An unavailable
  driver may report a suspected unsupported operation on a blocked event.
  Only a comparator with complete paired evidence may return `unsupported`
  as a proven difference.
- `full` intersects applicable legs for each outcome. `directions` provides
  A, B, C, converted forward, converted reverse and rollback views. Each
  domain has its own full and directional views. Never pool profiles or pins.

For every view, N counts mandatory outcomes, P counts complete matches and D
counts confirmed differences. The remaining N − P − D outcomes stay unresolved.
The report stores integer numerators and denominators and truncates displayed
percentages to two decimal places. An empty denominator displays `N/A`.

| View | Fraction | Seven matches, one difference, two blocked |
| --- | --- | --- |
| Confirmed compatibility | P / N | 70% |
| Conclusive coverage | (P + D) / N | 80% |
| Agreement among conclusive outcomes | P / (P + D) | 87.5% |

Functional, direct transfer, conversion and recovery decisions require
positive exact agreement separately in their respective directions.
`compatibility` requires a sealed scope with P = N > 0 across its mandatory
legs. Separate `integrity` cases require transfer steps in both direct and
converted directions plus rollback. `performance` and `service_limit`
cases require capacity measurements. These three gates stay outside the
behavioral denominator. Release requires all decisions and no blockers.
