# Compare isolated and composed R00 journeys

[The driver](journey_compare.py) starts two fresh private GitCrab labs in sequence.
The first runs the [contribution](contributor.md) through revocation. The second
publishes a package and release after merging, then sends [GraphQL](journey_graphql.md)
reads as the owner and contributor at all four checkpoints. Both require Git LFS.
No job or deployment runs. Deployment records exist only in the disposable database.

Use the PostgreSQL 17 tools, CE source and pinned clients from the contribution
instructions. Supply a [frozen scope](inventory.md), an independently recorded
binary digest and build revision. Unset BASE_URL, DATABASE_URL and FORGE_REPOS.
Use a short private TMPDIR with at least 655 MiB free and a new output directory
outside both checkouts. On a non-root Linux host run

```bash
python3 -B scripts/compat.py run compat.benchmark.test_journey_compare --timeout 90
run_comparison() {
  python3 -B tests/compat/benchmark/journey_compare.py \
    --binary "$FORGE_BIN" --binary-sha256 "$DIGEST" --source-sha "$SOURCE" \
    --scope "$SCOPE" --ce-source "$CE" --out "$OUT/$1.json" --fault "$1"
}
run_comparison none
run_comparison wrong-issue
```

The second command with a fault should return 1. Check that the failed selector
is the reloaded Developer read of R00Project with owner W04. The control queries
the other existing issue without changing the source branches or REST workflow.
Any other failure needs investigation.

* A return code of 0 requires all focused checks, all publication checks and all
  GraphQL checks to agree with their local expectations. REST and Git traces,
  roles, order, rejection results, IIDs, fixture commits, attachment digest and
  restart checkpoints must agree across the fresh labs.
* Each lab checks the actual merge parents and tree. Fresh merges can have distinct
  timestamps. The comparison retains their individual SHAs and binds the release
  to its own merge. The raw graph digests include database-generated identifiers
  and stay local to each lab.
* A behavioral difference returns 1. An invalid pin, dirty driver, changed input,
  unavailable prerequisite or other lab error returns 2. A nested successful
  contribution can still be followed by a failed cross-check. Read the outer
  outcome and retain both runs.

This exercises a focused subset of #888. It gives no component votes and no
paired credit. The other roles, clients, transfers, CE counterpart and performance
runs remain open.
