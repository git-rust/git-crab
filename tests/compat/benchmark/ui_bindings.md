# T04 cases for an F01 review

Use this offline supplement with an unapproved [F01 draft](inventory.md) that
already has a review stream and full profile. It proposes four required web
states. Source links are a separate inventory decision. Neither output records
a behavioral pass.

## Inputs

Keep the original [T04 guide and topic captures](ui.md) private. Each needs its
own original F01 directory, including the inventory and lock. The new draft
may differ from those directories. Every selected state must be byte-equivalent
after canonical encoding, including its CE anchor, handler, owner, required legs
and any E8 assignment. The guide importer recognizes the earlier catalog where
the topic adapter was absent. It replays that catalog against its own lock.

Use Python 3.12 with Pillow and WebP support, Git, the pinned CE checkout and
the local candidate source history. Retain the reviewed guide implementation
at `562bb96478c54e53b712058d05f09c043114b5ab` and topic-capable implementation
at `cb3fb5af2fecc7388dbc6051f7c43d69425bde73`. A shallow clone may lack them.
The receipts record those reviewed files. The original reports identify the
binary, Chromium and fonts. They do not attest the exact runtime driver or pair
the binary to a source commit. Check the source and binary against independent
build records before supplying both. The command resolves each handler in that
source revision and records its line and file digest.

Supply SHA-256 receipts from trusted records for each `scope.lock.json`, each
`ui.json` and the input profile. The target lock pins the prior review bytes.
Use a fresh private destination outside the checkouts and input directories.

```bash
umask 077
b=tests/compat/benchmark
args=(
  --scope "$DRAFT" --scope-receipt "$DRAFT_LOCK_SHA256"
  --reviews "$REVIEWS" --profile "$PROFILE" --profile-receipt "$PROFILE_SHA256"
  --ce-source "$CE" --source-sha "$SOURCE_SHA" --binary-sha256 "$BINARY_SHA256"
  --guide "$GUIDE" --guide-receipt "$GUIDE_SHA256"
  --guide-scope "$GUIDE_SCOPE" --guide-scope-receipt "$GUIDE_LOCK_SHA256"
  --topics "$TOPICS" --topics-receipt "$TOPICS_SHA256"
  --topics-scope "$TOPICS_SCOPE" --topics-scope-receipt "$TOPICS_LOCK_SHA256"
  --out "$OUT"
)
python3 -B "$b/ui_bindings.py" write "${args[@]}"
python3 -B "$b/ui_bindings.py" verify "${args[@]}"
python3 -B scripts/compat.py run compat.benchmark.test_ui_bindings
```

## What to inspect

- `bindings.jsonl` lists the original plan, CE source, role, variant, locale,
  viewport, HTTP status, local issues and captured image hashes per proposed
  case. Each image is checked against its decoded RGB pixels and dimensions.
  The four Chromium clients combine desktop and mobile with en-US and ru-RU.
- Anonymous sign-in contributes four cases, reporter README files eight,
  guest wiki four and anonymous topic browsing twenty. The four additional
  wiki owner observations and four modified-link controls never supply cases.
  A guest 404 retains its HTTP failure and missing snapshots. Both open and
  refresh remain scheduled on all six legs. Missing CE runs, locale copy
  differences and incomplete candidate behavior remain unresolved.
- `source-links.jsonl` lists only page entries and CE frontend files whose
  declared script has one catalog consumer, an identical path and Git blob,
  and the same domain as the required state. Shared scripts, unclaimed
  scripts, different owners and previous dispositions stay unchanged.
  A link says nothing about whether that state was opened.
- `reviews.jsonl` appends the proposals to the original bytes. `profile.json`
  keeps the original cases in order and appends the browser schedule.
  `summary.json` records input receipts, output hashes, local differences and
  zero votes. Exit zero means replay completed, even when differences exist.
  Exit two means the inputs or output could not be verified.

After reviewing the proposals, use a separate directory for the new F01
draft. Inspect its diff and outstanding blockers. This step rewrites no input.

```bash
python3 -B "$b/inventory.py" --ce-source "$CE" --e8 "$E8_PLAN" \
  --previous "$DRAFT" --reviews "$OUT/reviews.jsonl" --out "$NEW_DRAFT"
```
