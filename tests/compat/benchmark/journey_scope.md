# R00 private path REST calls

Use this offline supplement to the [coverage audit](coverage_audit.md) for
a completed [contributor](contributor.md) or [Chromium](journey_browser.md)
diagnostic. It counts local REST observations on synthetic data. It grants no
component votes, CE behavioral passes or transfer legs.

## Reproduce

Retain independent SHA-256 receipts for the F01 lock, the individual report
and optionally the W-domain selector summary. Keep the report in a private
directory. Supply the server revision and executable digest of the target build
separately. The checkout needs the pinned CE 19.6.2 route fixture and the local
Git objects for the recorded driver and the source anchors listed in
`journey_scope.py`. No application services are used.

Each of the six request and schedule files is bound by filename, SHA-256
and a reviewed Git revision. The two accepted schedules at `fead8663` and
`50545185` emit the same 32 ordered selectors. Only the return container of
the page view sequence changed. The driver snapshot must reproduce each
reviewed blob. Unrecognized or missing files fail the audit. The original
contributor transport without an observer cannot attest browser reads.

The contributor files at `e4b2ec4c` use the same default and browser
routes. They add an optional Git readback after CI artifact removal.
The retained checkout requires publication and coordinator evidence.
The coordinator schedule remains outside this scope audit.

```sh
python3 -B tests/compat/benchmark/journey_scope.py \
  --scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" \
  --report "$REPORT" --report-receipt "$REPORT_RECEIPT" \
  --source-sha "$BUILD_SHA" --binary-sha256 "$DIGEST" \
  --out "$NEW_PRIVATE_FILE"
```

Choose a new file outside the source and input directories. To measure overlap
with the focused domains, add all three options on the same invocation.

```sh
  --selectors "$SELECTORS" --selector-receipt "$SELECTOR_RECEIPT" --evidence "$DIAGNOSTICS"
```

The optional comparison calls the [selector](selector_inventory.md) replay from
the coverage audit, including its original input and byte checks. It requires the
same requested build. Only current registered calls populate the comparison.
A missing baseline leaves `comparison` null. Repeated calls and multiple roles
never add keys. `journey_only` is relative to that specific retained baseline.
An incomplete baseline cannot establish that a domain has no implementation.

## Read the result

- `core` checks 69 ordered requests including role, method, parameter names,
  exact HTTP status, readbacks and removal. Its 18 distinct route IDs come
  from recorded steps. A declaration has to agree with the trace exactly.
- `browser` checks 32 additional authenticated API reads in the Chromium
  diagnostic. Only the recorded `api` value supplies the response. The
  observer constructs each URL in `journey_browser_local.py`. The probe
  sends a separate GET in `journey_browser_probe.py`. The logged selector
  and reviewed driver files bind those reads to three CE IDs. Two repeat the
  issue and MR reads. The file read adds one key. A plain contributor report
  has no such observations.
- `observations` distinguishes logged route templates from driver bindings.
  A 2xx indicates HTTP success only. A 404 for the removed developer checks
  denied access. A 404 for the owner's membership lookup checks absence.
  Git probes, browser page status, unlogged session checks, the deliberate
  decoy control and client-side background traffic add no REST keys.
- `current_keys` and `historical_keys` separate builds by both server pins.
  All observations in a report share its `current` flag. Browser differences
  are retained even when the corresponding REST read returned 200. No UI
  assertion can fill a missing API response.

Exit 0 means the audit reproduced. Exit 2 means invalid evidence, a missing
driver, an incompatible baseline or an output error. A local difference can
produce a valid audit. The receipts and reviewed request builders establish
trace consistency only. Use the full audit for F01 regeneration, paired
evidence for compatibility and separate drivers for other composed flows.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_journey_scope --timeout 90
```
