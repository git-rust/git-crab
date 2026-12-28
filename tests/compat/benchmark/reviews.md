# W05 merge request, diff discussion and merge history

This [W05 subset](https://github.com/git-rust/git-crab/issues/870) covers 20 named contracts on 11 REST operations. A disposable private Git project has an owner and a Reporter. The owner pushes the original branches and a lightweight tag over HTTP. The diagnostic makes 62 REST observations and checks seven fresh Git clones across two server restarts. A successful response alone cannot establish that an operation persisted.

## Run locally

Use the [T05 Git HTTP prerequisites](clients.md), PostgreSQL 17 tools, a short private TMPDIR and the local GitLab FOSS CE 19.6.2 checkout at `1d622aeef067af01274e9569ac3760c8c15c7e1d`. Use a non-root worker without external access. Unset BASE_URL, DATABASE_URL and FORGE_REPOS. The builder supplies a trusted binary and its digest and source revision. Use a fresh output file outside both checkouts.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_reviews
python3 -B tests/compat/benchmark/reviews_local.py \
    --binary "$FORGE_BIN" --binary-sha256 "$EXPECTED_BINARY" \
    --source-sha "$VERSION_SHA" --ce-source "$CE" --out "$OUT"
```

Exit 0 requires the complete local timeline with matching projections. Exit 1 signals a contract or Git difference. Exit 2 indicates unavailable inputs, incomplete evidence or a lab failure. Check the stage, step count and rejected mutations independently. The digest verifies the binary. Its source revision is declared. A clean committed driver is required for reproduction.

## Timeline

1. Open a same-project MR from topic to main. Poll read-only MR detail and diff versions with a ten-second readiness deadline per resource and an eight-second transport timeout per request. Never retry writes. Compare the source SHA, diff refs, first version, patch and parent IDs. The Reporter comments on the second added-file line in the guide. The owner replies, resolves and reopens the thread.
2. Push another commit that appends a third line. Check both versions newest first, including the original patch, stable IDs, discussion authors, note order and line position. A position must refer to a reviewed commit. Both the original and the new head are allowed after the push pending a paired CE check of reanchoring.
3. Restart, read both versions and post a new reply on the existing thread. Resolve it. Attempt a Reporter merge with the current SHA and an owner merge with the previous SHA. After each rejection, compare refs, the original and current blobs, open state, both versions and all discussion notes. Merge as owner with the current SHA while retaining the source branch.
4. Restart again. Verify merge metadata against the prior response. The default branch must point at the returned merge commit, its two parents must be the old target and updated source in order, and its tree must equal the source tree. Read both versions and the resolved thread once more.

## CE expectations

Each case has a pinned RSpec selector and a source digest in the report. Relevant examples include [merge conditions](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/merge_requests_spec.rb#L4308-4327), [diff versions](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/merge_request_diffs_spec.rb#L17-86) and [discussion examples included by the MR API](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/discussions_spec.rb#L114-128).

The [discussion request specs](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/support/shared_examples/requests/api/discussions_shared_examples.rb#L181-185) require HTTP 400 when creating a thread without a body. The same applies to a [reply without a body](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/support/shared_examples/requests/api/discussions_shared_examples.rb#L306-310) and [resolution without a resolved parameter](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/support/shared_examples/requests/api/resolvable_discussions_shared_examples.rb#L85-90). Each negative case runs once without a body or Content-Type and once with an empty JSON object. The first mirrors the upstream example. The second follows the required [API parameters](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/discussions.rb#L110-323). Each attempt has its own readback.

Only synthetic seed SHAs, fixed selectors, status, envelope type and contract findings are retained. The dynamic merge ID and time are checked in memory. Credentials, note bodies, participant IDs, full responses and service logs are excluded. The profile declares all six F02 legs and the proposed REST mappings. These single-engine results provide zero paired or transfer credit. Forks, rebase, force-push, approvals, squash, deletion, CI gating, notifications, cross-project effects, concurrency, live CE, DB Swap and performance are outside this subset.
