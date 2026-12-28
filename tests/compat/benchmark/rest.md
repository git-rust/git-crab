# REST v4 registration and the T02 branch contract

The [register](rest.py) reconciles all 1,544 exact method and template IDs with
the CE 19.6.2 route capture, an [F01 lock](inventory.md), the pinned E8 export,
the DB Swap case map and the Rust routes at the lock's GitCrab commit. The CE
source pin is `1d622aeef067af01274e9569ac3760c8c15c7e1d`. Read all inputs
from local files or Git objects. No service is contacted.

## Build the register

Use a private working directory outside the checkouts. Supply the F01 lock
directory, the original E8 TSV and the pinned FOSS checkout. The GitCrab object
database must contain the lock's commit. Run from the repository root.

```bash
export GIT_NO_LAZY_FETCH=1
b=tests/compat/benchmark
python3 -B scripts/compat.py run compat.benchmark.test_rest
python3 -B "$b/rest.py" --scope "$scope" --ce-source "$ce" --e8 "$e8" --out "$work/register"
```

* `rest.jsonl` retains parameter names, wildcard names, optional path forms,
  normalized DB Swap keys, the CE mount blob, CE OpenAPI, documentation and
  request spec references where located, E8 intent and static Rust dispatch
  hints. A dispatcher can still reject the operation. Missing static hits
  need live investigation. CE registration originates in the pinned capture,
  without reloading Rails. Static checking of individual Ruby route definitions
  in this adapter is limited to the branch listing.
* `review.jsonl` proposes one F01 mapping. `profile.json` describes its three
  role cases. Review the mapping and merge it once with other F01 reviews by
  exact key. Do not edit the existing lock. Recompile from a clean checkout
  of the intended candidate. An incomplete F01 lock exits 1 with blockers.
* `status.json` lists the unassigned and uncovered IDs for this adapter in each
  phase. E8 registration and the legacy DB Swap map give no execution credit.
  Even a complete diagnostic slice records zero global behavioral passes.

```bash
python3 -B "$b/inventory.py" --ce-source "$ce" --e8 "$e8" \
    --reviews "$work/register/review.jsonl" --out "$work/reviewed"
```

## Run the read-only slice

The [branch adapter](rest_branches.py) needs an isolated A pair, private
project `swap-lab/sample`, default branch `main` and exactly one other branch
`zulu`, both at the same known synthetic commit. Use Reporter, authenticated
nonmember and anonymous sessions. Set `use_new_branches_finder_api` and
`branch_list_keyset_pagination` off and `only_positive_pagination_values` on.
Confirm these preconditions independently on both instances before recording
`fixture_ok`. Let the owning lab remove its disposable data. This adapter
creates no project, identity, token or repository.

The lab calls `rest.capture(reviewed_directory, run, get, bundle_directory)`.
Use `pathlib.Path` arguments, a fresh destination and [F02 run metadata](ledger.md)
bound to the new scope, fixture, configuration and exact profile. Keep the
returned receipt independently. The trusted callback
`get(side, role, relative_target)` performs one GET against the selected
disposable loopback origin with redirects disabled. Keep credentials inside
the transport. Return an [F05 observation](oracle.md) with status, parsed
JSON, contract headers, transport and setup flags, and observed effects.
Include Content-Type, Link, X-Page, X-Per-Page, X-Prev-Page, X-Next-Page,
X-Total, X-Total-Pages and any Location when present. Preserve missing headers,
repeated values, nulls and real HTTP errors. Exclude secrets, Date and request
IDs. Do not invent a successful response on transport errors. Raise
`OSError` for connectivity failures.

The Reporter walks both offset pages, a search matching only the second
branch, an empty filter, page zero and malformed per_page. Each other session
checks the 404 envelope. Expected page links are computed independently.
The comparator validates filter retention, page identities, totals, both
absolute URL origins and exact body types. It rechecks the three compiled CE
schemas against their Git blobs before CLI replay. The full commit object
remains in private evidence. The driver records the five other legs as
blocked. Only one attempt is supported.

```bash
python3 -B "$b/rest.py" --scope "$work/reviewed" --ce-source "$ce" --e8 "$e8" \
    --bundle "$bundle" --receipt "$receipt" --commit "$commit" \
    --reference-origin "$reference" --candidate-origin "$candidate" --out "$work/replay"
```

Exit 0 means the register was built or every role in the requested A slice
matched. Exit 1 preserves an unsuccessful slice, including invalid controls
and lab errors. Exit 2 reports unavailable or inconsistent inputs. Inspect the
case states before attributing a discrepancy. One differing role leaves the
route uncovered. The [offline controls](test_rest.py) inject a transport,
tamper with one role, mutate a field, drop a filter and reject bad schemas.
They do not demonstrate live parity.

## CE evidence and boundaries

* [Branches registration](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/api/branches.rb#L53-106)
* [Offset request examples](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/branches_spec.rb#L53-97)
* [Validation examples](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/branches_spec.rb#L255-277)
* [Escaped path and anonymous denial](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/branches_spec.rb#L385-409)
* [Pagination headers](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/gitlab/pagination/offset_header_builder.rb#L20-73)
* [Schema root](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/fixtures/api/schemas/public_api/v4/branches.json)

## Focused HTTP client

[rest_client.pair](rest_client.py) supplies the GET callback for the lab.
Inside the owning F03 supervisor, pass dictionaries keyed by `reference` and
`candidate`. An origin has an immutable F04-style lease with `base`, `owner`,
`database` and `repositories`, and an independent `verify()` method checking
the running process or container and resources. Credentials stay in memory
under `reporter`, `outsider` and `anonymous` (empty). A trusted
`observe(side, role)` returns a boolean fixture check and the cumulative
effects list. Never replace the observer with a constant on a live run.

```python
get = rest_client.pair(origins, credentials, observe)
receipt = rest.capture(reviewed_directory, run, get, bundle_directory)
```

The transport rechecks the lease before each request. It uses direct HTTP
on a checked IPv4 loopback port and accepts only the planned role targets.
The supervisor still owns boot, provisioning, observation and teardown.

## GitCrab only

The [local diagnostic](rest_local.py) creates a temporary PostgreSQL 17
cluster over a Unix socket and starts a loopback GitCrab twice. It uses
synthetic accounts and a private repository. It pushes both branches over
Git HTTP and checks their exact heads and membership before and after each
read batch. A restart reuses the same PostgreSQL, repository and port. The
second run opens fresh connections. It compares all 11 status, selected
header and parsed body observations with the first batch. No capture is
promoted to a CE control.

```bash
python3 -B scripts/compat.py run compat.benchmark.test_rest_client
python3 -B tests/compat/benchmark/rest_local.py --ce-source "$ce" \
    --binary "$bin" --binary-sha256 "$known_sha256" --source-sha "$build_commit" \
    --out "$work/gitcrab-only.json"
```

Supply the digest and source revision from the build record. The binary
digest is checked, the source association is a declaration. Keep the output
outside both source trees. Put PostgreSQL 17 utilities and Git on PATH.
Choose a private TMPDIR with a short pathname for the socket. Unset
BASE_URL, DATABASE_URL and FORGE_REPOS. Exit 0 indicates local agreement
with the assertions and stable reads. Exit 1 indicates a local discrepancy.
Exit 2 indicates unavailable prerequisites or a blocked run.

Two additional controls use the numeric ID that the CE request spec uses
by default. A Maintainer also checks malformed per_page by escaped path.
The [disabled flag cases](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/branches_spec.rb#L280-302)
retain the error for nonnumeric per_page. The page-zero assertion is specific
to the enabled flag. The
[offset helper](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/lib/gitlab/pagination/offset_pagination.rb#L113-118)
requires at least one page even for zero results.

Live paired execution, the remaining route fixtures, keyset and omitted
totals, write verification, multipart, binary and conditional requests,
retries, transfer witnesses and performance checks remain separate work.
