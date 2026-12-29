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

## Resolve dynamic singletons from the full native catalog

For a separate review, supply `--gem-cache "$GEM_CACHE"` to both commands
above with a fresh output directory. Follow the [offline QA module
setup](rspec.md#full-qa-registration-using-a-limited-set-of-modules).
This option builds the checked gems and repeats native RSpec registration
each time. The ordinary Ruby syntax review remains available without the
cache. An incomplete native run blocks the requested review with exit 2.

Native discovery resolves declarations that the syntax review cannot
assign safely, including specs using shared contexts. The collector
requires all 368 IDs and their original definition and inclusion locations.
A row can be linked only when exactly one ID originates in that spec.
The source anchor records the definition and inclusion chain separately.
For the Web IDE upload case this preserves the example at line 15 and
the inclusion at line 46. Six npm examples with a common definition
remain associated with their respective multi-example files.

On the draft with 112 source links this proposes 19 additional links.
The other 81 files with multiple IDs and 26 without example IDs do not
receive a target. Review the proposed owner and source for each link before
recompiling. The links do not remove an example, assign a behavioral
scenario or grant credit for any leg.
