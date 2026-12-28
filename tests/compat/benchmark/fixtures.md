# Synthetic tenants for paired REST checks

The offline command prints a versioned plan. Use a 32-bit unsigned integer for both seed
and shard. The same inputs reproduce synthetic names, issue titles, role expectations and
origin markers. Each profile or shard uses a different namespace. The plan includes the
pinned GitLab FOSS revision and a digest of the [E8 capacity baseline](../../../tools/e8/capacity-v1.json).

```sh
python3 -B tests/compat/benchmark/fixtures.py --profile populated --seed 35 --shard 0
python3 -B scripts/compat.py run compat.benchmark.test_fixtures --timeout 90
```

| Version 1 profile | New accounts | Groups | Projects | Issues | Nonempty pages at 20 |
| --- | ---: | ---: | ---: | ---: | ---: |
| small | 6 | 4 | 4 | 1 | 1 |
| populated | 6 | 4 | 4 | 21 | 2 |
| capacity | 6 | 4 | 4 | 101 | 6 |

The tenant has a public root, an empty private subgroup and a private team nested under a
division. The four projects are public and internal projects under the root, a private team
project and a private personal project. Issue titles include Unicode. The client also checks
one empty page after the last result, every issue's author and project, and the order of the
logical issue aliases across origins.

## Access matrix

Each actor reads every project. The following expected outcomes are hypotheses for the
provisioning checks. Validate them on both real products before counting coverage.

| Actor | Source of private team access | Private team | Internal | Public | Personal |
| --- | --- | ---: | ---: | ---: | ---: |
| Anonymous | None | 404 | 404 | 200 | 404 |
| Outsider | Temporary Guest grant revoked | 404 | 200 | 200 | 404 |
| Guest | Project 10 | 200 | 200 | 200 | 404 |
| Reporter | Project 20 | 200 | 200 | 200 | 404 |
| Developer | Team 30 | 200 | 200 | 200 | 404 |
| Maintainer | Project 40 | 200 | 200 | 200 | 404 |
| Owner | Group 50 | 200 | 200 | 200 | 200 |
| Administrator | Instance | 200 | 200 | 200 | 200 |

The client checks both direct and effective member lists, and verifies the outsider's
denial, successful read during the temporary grant and denial after revocation.

## Supervisor contract

The CLI has no network mode. A trusted supervisor can import `fixtures` and call
`provision(reference, candidate, seed=35, profile="small", shard=0)`. Each argument is
an `Origin(lease, verify, admin)` with a disposable administrator token held in memory.
A `Lease` binds a literal IPv4 loopback HTTP endpoint, administrator ID, owning run ID and
canonical database and repository store identities. The supervisor must derive them from
its own resources, isolate outbound traffic and disable delivery. Before each request,
`verify()` must independently re-read the current lease or abort. Returning a cached
object cannot prove ownership. The in-process tests simulate this interface.

The two installations must have empty project lists, different endpoints, independent
credentials and disjoint ownership and storage identities. The second origin must still
be empty after the first is seeded. The client creates users and projects in opposite orders,
checks that their physical IDs vary, and verifies distinct markers in each root description.
Each generated token must resolve to its intended synthetic identity. Account creation times
must fall within the measured UTC provisioning interval with five seconds of tolerance.
Both sides use a single expiry two calendar days after the start. Runs longer than ten
minutes fail the final clock check. Per-request timeouts remain active throughout.

On success the return value contains synthetic aliases, counts, plan and observation digests,
markers, expiry and counts of differing IDs. Keep this evidence private. The result excludes
passwords, tokens, email addresses, physical ID values, storage paths and raw responses.
On failure discard both disposable installations through their owner. Retrying in the same
namespace is rejected. Never point the client at a shared installation.

## Evidence boundary

The tests use two local HTTP fixtures, repeat a seed twice with clean in-memory stores and
exercise a different seed. They cover altered credentials, a missing inherited grant, a lost
revocation, clock drift, a shared backend and changed storage ownership. This tests the client.
Real CE and GitCrab runs still need the [lab supervisor](lab.md) to supply verified leases.
Checkpoint restore, grant expiry, shared groups, blocked actors, bots and service identities
remain pending. Git history, large and binary files, stale references, forks and recreated paths
are marked `planned_only`. The capacity profile exercises pagination only and supplies no
performance evidence.
