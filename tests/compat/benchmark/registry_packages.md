# W08 generic package registry

This first [W08 subset](https://github.com/git-rust/git-crab/issues/874) checks eight project-scoped REST operations through a real curl process. It covers the generic registry on a fresh PostgreSQL 17 project and two application restarts. The driver requires curl 8.14.1 from the [T05 client matrix](clients.tsv). It records the version and binary digest independently of the T05 availability probe.

## Run

Use an unprivileged worker without external access, PostgreSQL 17 tools on PATH and a short private TMPDIR. Unset BASE_URL, DATABASE_URL and FORGE_REPOS. Supply a trusted binary and the builder's SHA-256 and source revision, a local GitLab FOSS CE checkout pinned to 19.6.2 at `1d622aeef067af01274e9569ac3760c8c15c7e1d`, and a fresh output file outside both checkouts. The digest verifies the binary. The source revision remains a declaration.

```sh
python3 -B scripts/compat.py run compat.benchmark.test_registry_packages
python3 -B tests/compat/benchmark/registry_packages_local.py \
    --binary "$FORGE_BIN" --binary-sha256 "$EXPECTED_BINARY" \
    --source-sha "$VERSION_SHA" --ce-source "$CE" --out "$OUT"
```

The smoke harness owns the database, private project, synthetic identities and loopback listeners. curl receives the token through standard input. The client ignores startup files and proxies, uses HTTP only on the owned loopback port and never follows redirects. Only constant inert bytes are uploaded. No package is installed, unpacked or run. The report excludes credentials, raw payloads, response bodies, actor names and identifiers.

## Checks

1. A Reporter cannot publish in the private project. A Developer publishes version 1.0.0, then uploads different bytes to the same coordinate under the default duplicate policy. An anonymous read is denied. A Reporter can read both files by ID and receives the newer bytes at the named coordinate.
2. Restart and recheck the package, file IDs and bytes. Publish 2.0.0 with `select=package_file`. Validate its returned ID, sorted listing, exact version filter and both download paths. A Developer cannot delete the first package or the new duplicate file. Verify their state again before deletion by the owner.
3. Delete the newer file. A retry and an ID download must both report 404. The first file must become available by name. Delete version 1.0.0, check that its metadata and bytes are unavailable and verify version 2.0.0 remains listed.
4. Restart once more. Retry the first deletion and recheck both the missing old version and the surviving second version.

The 58 observations include 17 successful byte comparisons, seven named SHA-256 response header checks, media types, lengths, list counts, ordering, status codes and deletion response bodies. Catalog entries bind the expectations to pinned [generic package](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/generic_packages_spec.rb), [package file](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/package_files_spec.rb) and [package management](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/spec/requests/api/project_packages_spec.rb) examples. Duplicate-coordinate resolution follows the [last installable matching file](https://gitlab.com/gitlab-org/gitlab-foss/-/blob/1d622aeef067af01274e9569ac3760c8c15c7e1d/app/finders/packages/package_file_finder.rb#L10-28). The direct loopback fixture also expects an explicit Content-Length with no intermediary transfer encoding.

Exit 0 requires every local observation, 1 indicates an observed difference, and 2 signals a missing prerequisite or incomplete timeline. Inspect per-step outcomes for blocked reads. REST mappings and the six-leg profile describe planned work. These single-engine checks grant zero transfer or paired credit. Native dependency clients, other formats, restricted duplicate policies, cross-project and group scope, job and deploy identities, object storage, cleanup accounting, live CE, DB Swap and performance are still open.
