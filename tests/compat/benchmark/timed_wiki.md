# P02 wiki search on an isolated candidate

[timed_wiki.py](timed_wiki.py) supplies the owner request for
[wiki-search-v1](workloads/wiki-search-v1.json). Use the disposable application
and PostgreSQL lifecycle from [samples_local.py](samples_local.py). There is
no URL option. The caller verifies the process and binary, provides the new
`swapowner` credential and checks that no CI pipeline or job was created.

Call `setup(proc, port, token)` before starting the timing window. The function
uses the live process lease and an integer port on 127.0.0.1. It creates a new
public project with a README on `main`, disables builds and Auto DevOps and
checks the project ID, namespace, visibility and branch before writing pages.
Public visibility belongs to the disposable fixture only.

The setup reproduces the [wiki search fixture](../wiki_search.py). It seeds
`Focus Doc`, `Guide/Notes` and `Distant`. Both URL forms must produce the
same four matches. The second two-item page must contain the final two hits.
An absent ref must yield an empty array and anonymous search must return
HTTP 401. Setup disables wiki access on that same project and requires an empty
result. It restores access, rereads all three pages with their original IDs and
checks the results again. A failed control prevents timing.

The returned function takes no arguments. Each call opens one fresh connection
for the exact request below. The caller schedules eight warm-up calls and
eighty timed calls in one lane. Transport failures propagate without a retry.

```text
GET /api/v4/projects/{project}/search?scope=wiki_blobs&search=fOcUs
```

| Path | Start line | Expected content |
| --- | ---: | --- |
| Focus-Doc.md | 1 | Full page with its Git blob ID |
| Distant.md | 1 | First hit followed by two context lines |
| Distant.md | 15 | Two context lines followed by the second hit |
| Guide/Notes.md | 2 | Two lines on either side of the uppercase hit |

Each result contains only `status`, `json` and `projection`. The client checks
the JSON media type and decoding. Only HTTP 200 and an exact typed match of
all four ordered records yield a projection. The comparison includes every
field, the concrete project ID, null group ID, file names, ref, blob IDs,
case and trailing newlines. The other three hits must have null blob IDs.

After checking the actual ID, `expected()` uses the literal `{project}` in
its place in each record. SHA-256 of the canonical ledger JSON is
`5a6c52e7faac427c898f873fdb866ff89881db210b7c31945b7531dec50ef8b2`.
A refusal, invalid JSON or a different result leaves `projection` null.

Run the controls without sockets or services.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_timed_wiki --timeout 90
```

This driver checks the candidate response against the fixed fixture. The
upstream schema validation remains in the original compatibility test. This
module supplies no paired CE measurements, compatibility votes or performance
approval.
