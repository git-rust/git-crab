# Which Rust objects survive Phase C?

This offline diagnostic for [D04](https://github.com/git-rust/git-crab/issues/882)
reads the private DB Swap `results.json` for GitLab CE 19.6.2. It builds on the
[Phase C preconditions](direct_c.md) and checks the synthetic data defined in
[workload.py](../db_swap/workload.py) and [git_ops.py](../db_swap/git_ops.py).
It needs no Phase B, running service, database, network call or local credentials.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_direct_c_objects --timeout 90
python3 -B tests/compat/benchmark/direct_c_objects.py "$RUN/results.json" \
  --candidate "$CANDIDATE_SHA" --sha256 "$APPROVED_RESULTS_SHA256"
```

Supply the full candidate revision and an independently retained artifact digest.
A locally recomputed digest only identifies the bytes examined. Keep the source
capture private. Output contains version identifiers, counts, fixed diagnostic
labels and bounded error codes. It omits response bodies and raw logs.

## What the checks establish

| Object | Evidence in the Rust seed and the Rails replay |
| --- | --- |
| Private project | Path, description, visibility, disabled builds, direct Reporter grant, inherited Owner, grant author shape, guest denial and unchanged reread after a denied update |
| Label | Name and color on creation and subsequent reads |
| Git | Main, topic and tag names, topic guide path, encoding, length and bytes, plus the producer's clone, denied push, SSH preservation and new branch controls |
| First issue | Title, state, visibility flag and label on read, reread and page one |
| Second issue | Original title on page two, followed by a distinct new title on page three and the sequence control in replay |
| Merge request | Title, state, source and target branch on read and reread |
| Issue and merge request notes | Exactly one expected user comment per marker and parent type. The old note must survive adding the new one. The new marker must be absent before the write. System notes with other text are permitted. An unverified discussion blocks attribution of its notes. |

The seed must account for one project, two issues, one merge request and one Git
HEAD. A shortfall blocks the replay projections even if the copy witness has
positive counts. Extra objects need separate attribution. This diagnostic can
still inspect their projections but cannot declare the subset complete.

Each object has separate `seed` and `receiver` states. A skipped, malformed,
failed or missing selector yields `incomplete`. Failure to establish the origin,
both probes, or readiness blocks receiver interpretation. A `difference` means
a specific expected projection was contradicted by observed responses. For
example, `old_after_missing` means the old note was present before the write and
absent from the subsequent list. This could reflect API visibility or pagination.
A database-level deletion would need independent evidence. The test suite also
covers substitution of the second issue and undersized copies despite successful
producer controls.

Exit 0 requires all eight projections observed, exact counts and complete
`direct_c` evidence. Exit 1 means incomplete or divergent evidence. Exit 2
means rejected input. Even exit 0 gives zero behavioral passes and keeps
`phase_c_verified` false. The saved format masks IDs and usernames, so the
diagnostic checks their types and relies on the producer's identity selectors.
It cannot distinguish two objects with identical projections. The original
evidence gaps still apply, including independent store identity, prior deletions,
a committed write, restart and post-restart API, Git and browser readback.
