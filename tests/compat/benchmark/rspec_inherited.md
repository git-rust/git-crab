# T01. Inherited Developer writes

This offline control executes four original RSpec examples from GitLab FOSS
19.6.2 in a disposable archive. It verifies the embedded expectations using
synthetic responses. It runs no product services and grants zero behavioral
passes.

## Inputs and run

Follow [the native QA setup](rspec.md) for Ruby 3.4.10, Bundler 4.0.19,
the frozen QA bundle and local CE Git objects at
`1d622aeef067af01274e9569ac3760c8c15c7e1d`. Use the same F01 scope as QA
discovery. Choose a fresh output file outside the checkout.

```sh
python3 -B tests/compat/benchmark/rspec_inherited.py \
  --ce-source "$CE_CHECKOUT" --scope "$SCOPE_DIR" --out "$OUT/inherited.json"
python3 -B scripts/compat.py run compat.benchmark.test_rspec_inherited --timeout 90
```

The runner validates the scope and the original QA spec blob
`b1729484be56edbba468ec85281a331cfc660e13`. The ID prefix is
`./qa/specs/features/api/9_tenant_scale/user_inherited_access_spec.rb`.
Line numbers refer to RSpec's example definitions in the pinned file.

| ID suffix | Line | Group containing the Developer | Project | Operation | Expected status |
| --- | ---: | --- | --- | --- | ---: |
| `[1:1:1:2]` | 45 | Parent | Subgroup | Create file | 201 |
| `[1:1:1:3]` | 61 | Parent | Subgroup | Commit | 201 |
| `[1:1:2:2]` | 112 | Subgroup | Parent | Create file | 403 |
| `[1:1:2:3]` | 123 | Subgroup | Parent | Commit | 403 |

The spec declares `requires_admin` for fixture setup. The unmodified
`QA::Resource::Members#add_member` supplies the default Developer level 30.
The original file and commit request builders, API fabrication status checks,
exception classes and examples run from the archive. The helper supplies
in-memory groups, projects, actor, transport and a single synchronous attempt
instead of asynchronous permission propagation. No token, URL or account is
created. The two CLI push examples are outside this selection.

The second process swaps success and denial for every example. Each must fail
with an RSpec expectation error after exactly one corresponding request. A
missing gem, wrong line, filtered example, Ruby runtime exception or unexpected
exit cannot satisfy that control. Exit 0 means both synthetic controls ran as
expected. A blocked run records the failing stage. Neither run updates F01 or
counts as a live QA client, API compatibility, transfer or performance result.
