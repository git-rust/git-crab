# Two repository examples from the CE QA suite

[Enumerate QA](rspec.md) first to see the pinned IDs, their source locations
and any existing E8 assignments. This optional translation requires a local
FOSS CE 19.6.2 checkout or bare repository, its F01 inventory, Python, Git,
a matching disposable GitCrab binary and PostgreSQL 17 tools on Linux. Use a
short private temporary path with room for a fresh database. Run as an
unprivileged user with no application, database or repository variables set.

```bash
driver=tests/compat/benchmark/rspec_repository_local.py
args=(--ce-source "$FOSS" --scope "$SCOPE" --scope-receipt "$SCOPE_RECEIPT"
      --binary "$BINARY" --source-sha "$SOURCE_SHA" --binary-sha256 "$BINARY_SHA256")
python3 -B "$driver" "${args[@]}" --out "$OUT/repository.json"
python3 -B "$driver" "${args[@]}" --change tip --out "$OUT/tip.json"
python3 -B "$driver" "${args[@]}" --change file --out "$OUT/file.json"
```

Supply the externally recorded digest of `scope.lock.json`, the build revision
and its binary digest. Each run expects a fresh output file outside all three
trees. The driver checks the binary digest, F01 inventory, both required QA
IDs and their CE blobs. It records the caller's build revision. The receiver
runs only on loopback with private repositories and a temporary PostgreSQL
cluster. The same non-admin owner creates both projects.

* `add_list_delete_branches_spec.rb[1:1:1]` at line 35 first pushes the
  original file and message to main and a second branch. Check the absence
  of the proposed branch before creation, retrieve the branch to remove,
  then delete it. Compare both remote tips to the original commit. A fresh
  clone must have the expected remote names, current branch, Git object,
  commit subject and bytes on both checkouts. Repeat with another clone
  after the application restarts.
* `files_spec.rb[1:1:1]` at line 16 addresses the new project by encoded
  namespace and path. Send the repeated Unicode path `føo/bã®/føo/bã®`.
  Check the file identity, branch, ref, encoding and exact base64 content,
  delete the file using query parameters, require an empty tree and check
  the project deletion acknowledgement. The application may defer cleanup.
  The separate SVG example is outside these selectors.

Exit 0 requires all 15 steps to agree. Each negative control changes one
otherwise matching HTTP 200 response in memory. Exit 1 preserves the
difference and stops the affected example before its dependent deletes.
The other example must finish. An incomplete control, failed precondition
or unavailable service exits 2. Only the fixed check names, results and
provenance are persisted.

The branch example carries the upstream `requires_admin` and `smoke` tags.
The translation uses an owner on a fresh instance, a fixed project name,
a main default branch and direct Git and HTTP clients. It does not initialize
the upstream admin or QA hooks, run a CE peer, prove deferred cleanup,
or award any ledger credit. The E8 mapping for the file example is unchanged.
