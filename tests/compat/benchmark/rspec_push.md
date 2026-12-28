# T01. Inherited Developer Git CLI expectations

Run this with the [pinned QA bundle](rspec.md), the same F01 inventory
as the [REST controls](rspec_inherited.md), and a temporary directory
that permits Git hooks. Use a simple absolute path containing only letters,
digits, dots, underscores, slashes or hyphens.

```sh
python3 -B tests/compat/benchmark/rspec_push.py \
  --ce-source "$CE_CHECKOUT" --scope "$SCOPE_DIR" --out "$OUT/inherited-push.json"
python3 -B scripts/compat.py run compat.benchmark.test_rspec_push --timeout 90
```

The two remaining examples in GitLab FOSS 19.6.2
`./qa/specs/features/api/9_tenant_scale/user_inherited_access_spec.rb`
use a Developer added to exactly one group. The source commit and blob
are the same as for the four REST examples.

| Example | Line | Developer group | Project group | Upstream expectation |
| --- | ---: | --- | --- | --- |
| `[1:1:1:1]` | 30 | Parent | Subgroup | Push succeeds |
| `[1:1:2:1]` | 97 | Subgroup | Parent | CommandError containing `You are not allowed to push code to this project` |

The runner uses the original RSpec bodies, upstream push resource instance,
Git repository client and command runner. Synthetic factories provide a
project, a user, an immediate single attempt and no credentials. Each example
clones a new local repository, creates a branch, writes and commits
`test.txt`, and pushes via Git's file transport. The local bare receiver
uses a synthetic pre-receive decision. Each control checks the exact
attempted ref, unchanged default branch and final refs. An accepted push
also requires the expected tip, parent, message and file bytes.

A normal receiver must satisfy both upstream examples. Reversing both
decisions must fail both expectations. Changing only the rejection text
must fail only the subgroup example. The report retains the checked
observations for each completed control. Missing dependencies, a missing
push, a skipped example or an unexpected exception block verification.

The receiver never contacts CE or GitCrab. This exercises the upstream
Git client and the test expectations. It cannot certify authorization,
HTTP or SSH behavior on either product, DB Swap or performance. The
report always assigns zero product attempts and zero behavioral passes.
