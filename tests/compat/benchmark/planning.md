# W04 planning identities and event history

Run this [REST diagnostic](rest.md) against one disposable Linux GitCrab
with PostgreSQL 17 tools on PATH, Git and Python 3.12. Provide an
[F01 scope](inventory.md), a local GitLab FOSS CE checkout pinned to
19.6.2 at `1d622aeef067af01274e9569ac3760c8c15c7e1d`, and a trusted binary.
Use its expected digest and source revision from the build job. Output must
be a new private file outside the source and scope directories.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_planning
python3 -B tests/compat/benchmark/planning_local.py \
  --binary "$FORGE_BIN" --binary-sha256 "$EXPECTED_SHA256" \
  --source-sha "$SOURCE_SHA" --scope "$SCOPE" --ce-source "$CE" \
  --out "$WORK/w04.json"
```

The driver runs PostgreSQL over a Unix socket and two successive GitCrab
processes on the same loopback port and temporary storage. It verifies
both executables via /proc. It uses synthetic users, private projects,
disabled builds and direct HTTP without redirect following. Server logs,
timestamps, raw account data, identifiers, responses and tokens stay out
of the report. The output retains the pinned source paths, field failures,
synthetic action names, response counts and HTTP statuses.

## Replay the fixture

Reproduce a selector by rerunning the whole fixture in order. Each step
has a unique selector. Inspect its endpoint, expected status, actual status,
differences and the independent post-restart read. Setup provisions two
private projects using the T02 fixture account. Their creation is setup
outside the W04 denominator.

| Selector family | Independent checks |
| --- | --- |
| new, missing, denied | Create the control project's first issue before the primary project's first and second. Both projects must have IID 1 with distinct global IDs. Validate the author, short, relative and full references, zero linked MR count and outsider denial. |
| label, board, column | Create two labels, a board and its two lists. A nonexistent label must return 400 without adding a list. Reorder columns and compare label IDs, list IDs, positions, total and order after reload. |
| milestone, set, replacement | Assign A then replace it with B. Reapply B. Compare event IDs and timestamps across retry, second page and total. Replace Blue with Red and check the addition before removal. |
| delete, close, reopen, note | Delete milestone A, close and reopen the same issue, then add a note. Verify attribution, resource IDs, chronological event order, note content and outsider denial. |
| initial.verify, restart.verify | Repeat project-local references, controls, IID filtering before pagination, list order, state and assignment histories, and a 404 for the removed milestone event. Check surviving event IDs and timestamps against the first read. |

The expected history order uses CE ChangeLabelsService lines 25–30 and
ChangeMilestoneService line 27. The foreign key on resource_milestone_events
in db/structure.sql lines 63941–63942 deletes events tied to the deleted
milestone. Exact RSpec and source anchors are checked against Git blobs
by planning_local.py. The Ruby examples themselves are not executed.

The report links matching symptoms to #509, #735, #822, #823 and #836 for
triage. Check them against the tested binary revision before drawing any
conclusion about current main. Repeated failures of the same field on
different reads count as separate observations. Empty restart_drift only
means the selected projections were stable.

## Limits

Assigned keys are preserved by family. Only requested_routes had live
observations. Missing prerequisites block their own dependent requests,
leaving unrelated checks available. Exit 2 indicates setup or transport
failure. Exit 1 indicates an observed difference, blocked dependency or
restart drift. Exit 0 applies only to this diagnostic slice.

The recorded binary and driver revisions can differ from the scope's
candidate revision. No paired pass can be issued here. CE HTTP replay,
DB Swap, conversions, rollback, work items, bulk operations, transfers,
other issue event families, CRM, Service Desk, UI and performance remain
pending. The board test moves list positions through the API. Browser
dragging and card order still need independent verification.
