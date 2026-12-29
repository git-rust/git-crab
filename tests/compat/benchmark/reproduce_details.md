# R03 independent HTTP report control

Run this offline in a clean checkout with Python 3.12 and its standard library.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_reproduce_details --timeout 90
```

[The test](test_reproduce_details.py) produces two private temporary ledgers from
synthetic observations for the [R01 report](publication.md). Each uses a different
run ID. Both use the same locked profile, candidate and CE 19.6.2 pins. The second
ledger arrives in reverse order. No services are started. Temporary data is
removed after the test.

## Expected results

Two cases, three legs, two attempts, two steps and two sides give 48 events per
ledger. The expected rows follow directly from the fixture, independent of the
production scorer and renderer.

| Leg | Injected observation | Diagnostic rows |
| --- | --- | ---: |
| A | A successful write disappears on reload in both attempts | 2 |
| A | The first attempt has the wrong role. The next matches. Keep the difference and the mixed-attempt marker | 2 |
| B | Both sides of the first case are blocked at both steps on both attempts | 8 |
| B | The reference changes identity after the write. An earlier candidate difference cannot overrule the invalid reference | 2 |
| C | The HTTP adapter has no transaction probes. Both cases on both attempts remain lab errors without a failing HTTP step | 4 |

There are 18 diagnostic rows and only two scored outcomes. One is different and
one is unresolved. The control checks the actual CSV and HTML records, including
the multiplicity of blocked sides, aggregate markers, field aliases and private
rerun selectors. It independently joins both artifact references to the sealed
event index, then compares the normalized rows across runs. Comparing raw digest
values across runs would fail even for equivalent observations.

## Applying this check to other profiles

[reproduce.py](reproduce.md) applies the same checks to both submitted
runs, including profiles with no failures. For each incomplete attempt,
the verifier expects one row per unobserved side and step. For a complete
attempt, it reruns the locked F05 comparator and derives the first
difference. It also checks mixed outcomes across attempts for each case
and leg. Each artifact comes from the sealed index for that exact side,
attempt and step. A missing step has no artifact or step alias.

The verifier uses the same oracle and public field policies as R01.
It checks the output of the exporter independently. The hand-enumerated
18-row fixture above also tests these shared assumptions on a fixed input.

## Negative controls and limits

A deterministic exporter fault can survive rebuilding both public files with
the same faulty exporter. The tests inject a dropped row, a duplicate, reversed
artifact references, a reference from another attempt, an incorrect role
and a different selector in memory. They also remove a dashboard entry
or alter its visible role while retaining a correct CSV. The independent
checks reject each mutation. No source or saved capture is edited.

Passing these controls demonstrates consistency for this synthetic profile.
It gives no credit for a live transfer, fresh services, a second operator,
clean performance trials or recovery. Report reproducibility, benchmark
readiness and product readiness remain separate decisions.
