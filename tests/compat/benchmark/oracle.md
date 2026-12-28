# Comparing one benchmark attempt

[Oracle v1](oracle.py) validates a CE control and then checks a candidate against
that control. A match applies only to the selected case, leg and attempt. The
caller owns the approved scope, policy digest, transport, fixture and build
provenance. This module never starts an instance, reads a capture from disk or
awards overall compatibility.

## Reproduce the control and a difference

The [synthetic control](test_oracle.py) targets GitLab FOSS CE 19.6.2
(`1d622aeef067af01274e9569ac3760c8c15c7e1d`). It creates an issue as an
owner, reads it from a new session and verifies a denial. No live CE outcome
is implied. From the repository root, run

```sh
python3 -B scripts/compat.py run compat.benchmark.test_oracle
cd tests/compat/benchmark
python3 -B - <<'PY'
from oracle import compare
from test_oracle import ORIGINS, POLICY, observations

reference, candidate = observations("reference"), observations("candidate")
print(compare(reference, candidate, POLICY, origins=ORIGINS))
candidate["reload"]["body"]["author"] = 44
print(compare(reference, candidate, POLICY, origins=ORIGINS))
PY
```

The first call returns `match`. The second returns `difference` at
`reload`, path `/body/author`, reason `identity`. Keep the original artifacts
private. Use the same sealed case, leg, attempt and policy to reproduce a result.

## Input and ownership

Call `compare(reference, candidate, policy, *, leg="A", attempt=1, origins=None, probes=None)`.
Each side maps every planned step ID to one JSON observation. List the steps in
execution order in the policy. Dictionary insertion order has no meaning.

```json
{
  "version": 1,
  "case_id": "issue.owner.read",
  "steps": [
    {
      "id": "read",
      "status": 200,
      "effects": 0,
      "fields": {
        "/body/id": {"op": "bind", "domain": "issues", "name": "issue"},
        "/body/draft": {"op": "expect", "value": false}
      }
    }
  ]
}
```

A corresponding synthetic observation for one side is

```json
{
  "read": {
    "transport": true, "fixture_ok": true, "status": 200,
    "headers": {"Content-Type": "application/json"},
    "body": {"id": 31, "draft": false, "parent": null},
    "effects": []
  }
}
```

* Set `transport` only when there was an actual response. Set `fixture_ok`
  only for a valid setup. A real candidate 404 against a required CE 200 has
  both flags true and is a difference. Missing transport is a `lab_error`.
  A failed CE fixture or unexpected CE outcome is an `invalid_oracle`.
  Candidate setup failure is a `lab_error`.
* Require an explicit success or redirect status and at least one body
  assertion for each step. Use `/body` with expected null for an empty body.
  A 4xx control requires `"denial": true` and an exact `expect` rule on the
  full `/body` error. A 5xx control is always invalid.
* Pass lower- or mixed-case header names. Repeated headers use ordered lists.
  Two keys differing only in case are ambiguous. Keep the media type, page
  offsets and links. Drivers may include structured cookie attributes under
  `cookies` and synthetic session identities under `session`. Never use
  credentials as aliases. Bind two different session IDs in one domain to
  check a fresh read. Reuse object identities and assert expected saved values
  on that step.
* `effects` in each observation is the cumulative ordered callback or event
  list for that side. The policy records the expected count after every step.
  Each earlier list must remain an exact prefix. Include writes and retries.
  A driver that lacks an observer for a required effect must mark the step
  unavailable. It must not synthesize an empty list.
* An optional policy `poll` has positive integer `limit` and `timeout_ms`.
  Record the complete private `poll` trace as nondecreasing `elapsed_ms`
  samples from the same start and boolean `done`. The final response is
  compared normally. Different valid poll schedules are allowed. The oracle
  checks completion and bounds, leaving actual timeouts and tracing to the driver.
* For leg `C`, supply the sealed ActiveRecord `probes` observation. Both
  `read` and `write` must equal `["transaction completed"]`. The existing
  DB Swap transfer, startup and performance checks still apply separately.

## Per-field contract

All fields, including defaults and additional fields, compare strictly by
JSON type, key presence, ordered array contents and length. Null differs
from a missing key. Integers, floats, booleans and strings are distinct.
For wire-level decimal precision preserve the original lexical representation
as a string. Use `binary(data)` to project raw bytes to `length` and `sha256`
before sealing. Pin known bytes with an `expect` rule.

Rule paths are exact JSON Pointers over simple schema names and array indices.
Header path segments are lowercase. No wildcard skips or blanket substitutions
are supported. The same side's bindings survive only within the selected attempt.

| Operation | Parameters | Check |
| --- | --- | --- |
| `expect` | `value` | Require an exact typed literal on both sides. |
| `bind` | `name`, `domain` | Bind a nonempty string or positive integer at its origin. Preserve its type across the pair. Two objects in one domain cannot share an ID. |
| `ref` | `name` | Require the ID bound on this side at an earlier step or in the same step. |
| `url` | `path` | Require the exact declared side origin followed by this path, query and fragment. Expand known bindings such as `/issues/{issue}`. |
| `clock` | `name` | Bind a timezone-aware timestamp. Preserve fractional precision up to six digits. |
| `since` | `anchor`, `slack_ms` | Compare nonnegative elapsed times since a bound clock, preserving precision. Specify a justified nonnegative integer tolerance. |

Use `origins={"reference": ..., "candidate": ...}` only for declared URL
rules. Other URLs and dates remain exact. Use narrow, reviewed allowances
derived from the pinned CE behavior.

## Verified ledger input and results

For F02, call `run, scope, profile, events = ledger.verify(directory, receipt)`
with a trusted receipt. Pass that verified stream to
`compare_events(events, policy, leg="A", attempt=1, origins=origins)`.
Each event selects an observation by case, leg, attempt, step and side.
Every required side must occur once with state `observed` in one run.
Other attempts stay separate. Preserve blocked, skipped, missing and flaky
causes from the ledger for scoring. This adapter cannot validate a receipt
or establish that two drivers ran independently.

The result includes `case_id`, `leg`, `attempt`, `status`, `first_step` and
`diff`. Review the first mismatch before rechecking later steps. Diagnostics
expose public policy identifiers, field names and fixed reason codes only.
Unknown names become `*`. No raw values are returned. The control is checked
in full first so a malformed CE run cannot establish a product difference.
A profile still needs driver-specific capture, sealed per-case policies,
real paired execution, independent transfer verification and scoring.
