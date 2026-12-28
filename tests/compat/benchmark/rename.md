# R00 private project handoffs

Run the second journey of #888 on a disposable GitCrab. Use the same PostgreSQL 17
tools and short temporary path as [W07](pipelines.md). Provide a trusted local server
binary, its SHA-256, its declared source commit, the F01 lock directory and the
pinned GitLab FOSS 19.6.2 checkout. The driver validates source anchors in
`rename_data.RULES` and resolves the 20 borrowed REST keys in the lock before
creating data.

```sh
python3 scripts/compat.py run compat.benchmark.test_rename
python3 tests/compat/benchmark/rename_local.py \
  --scope "$SCOPE" --ce-source "$CE" --binary "$FORGE_BIN" \
  --binary-sha256 "$DIGEST" --source-sha "$SOURCE" --out "$OUT"
```

Set OUT to a fresh file outside the source and lock directories. Do not set
DATABASE_URL, BASE_URL or FORGE_REPOS. The driver creates all credentials,
repositories and a socket-only PostgreSQL cluster locally. It discards the
temporary fixture when done. Git clones have no checkout and HTTP redirects
are inspected without following them. No job is executed.

The owner pushes twice, leaves an issue open and deletes another, creates a
private fork, uploads a Git LFS object and embeds a PNG in the wiki. A reporter
inherits the original group. A maintainer inherits the destination. Reads at
four checkpoints test the original path, the new namespace, the renamed project
and a new server process on the same storage. A transfer uses exactly one PUT.
The recorder observes its status but withholds the acknowledgement from the
caller. Recovery reads the stable numeric ID and each path independently.
This simulates an acknowledgement lost at the application boundary. It does
not interrupt the socket, kill the process mid-write or retry a mutation.

The response for an old path must have an absolute numeric Location with its
query intact, the bare CE message and no Content-Type. At each checkpoint
the driver checks fresh clones and the file API, the fork origin, the LFS
pointer and downloaded bytes, the wiki Markdown and image bytes over HTTP
and Git, search, inherited membership and actor access, pending job and
pipeline, and both ordered push events without duplicates. The graph check
crosses these object boundaries. The offline negative controls change one
join at a time while the other objects remain independently valid.

The JSON output contains selector names, status, role, owner and differences.
Project search is supplementary to the pinned route capture. Git, LFS and
image reads have no REST vote. Exit 1 signals a difference, blockage or restart
drift. Exit 2 signals an incomplete run. A clean run is still single-engine
evidence. The source SHA is declared, and the executable digest is checked
on both starts. CE runtime, DB swap, conversion, UI, real Runner, external LFS
client, isolated versus composed timing and crash recovery remain unverified.
