# Link single-example QA files to T01 declarations

Use this optional [F01 review](inventory.md) on the combined unapproved draft.
A file and a required example may refer to the same source. The proposal
keeps both keys and all six legs of the required example. It adds no
scenarios and makes no claims about runtime selection or compatibility.

The tool rebuilds F01 from GitLab FOSS CE 19.6.2, E8 and the original review
stream. It checks the lock, the inventory, every prior profile binding and
the pinned set of 368 QA IDs. It verifies Git blob IDs before parsing the
specs as data with Ruby Ripper. No CE code runs.

For a link, require one catalog ID for the exact path and one literal
`it` block under `RSpec.describe` with matching example group depth and
all indices equal to one. Preserve reviewed sources and explicit owner
conflicts. An unreviewed W11 fallback for `features` can take the target
owner. Review the previous owner, proposed owner, blob and declaration line
in the private `source-links.jsonl`. The parser deliberately leaves shared
examples, ambiguous files and unsupported syntax for manual review.

## Replay

Use Python 3.12 and a trusted Ruby on PATH with JSON and Ripper
(tested with Ruby 3.4.5). No QA gems or application instances are needed.
Supply independent receipts for the prior scope lock and profile.

```bash
umask 077
b=tests/compat/benchmark
args=(--scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT" --ce-source "$CE"
      --e8 "$E8" --reviews "$REVIEWS" --profile "$PROFILE"
      --profile-receipt "$PROFILE_RECEIPT" --out "$PRIVATE/qa-links")
python3 -B "$b/qa_source_links.py" write "${args[@]}"
python3 -B "$b/qa_source_links.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_qa_source_links --timeout 90
```

After review, recompile with the new `reviews.jsonl` and the previous
directory as `--previous`. Check that only the proposed `ce_qa_file` IDs
changed, no rows were excluded, and the profile bytes are identical. The
compiler still exits 1 while blockers remain. Run [native discovery](rspec.md)
separately for runtime selection.
