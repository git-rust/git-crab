# W08O local Registry control

[oci_local.py](oci_local.py) uses the [T05 client IDs](clients.tsv),
[temporary PostgreSQL cluster](snapshot.py), [E8 OCI format](../../../tools/e8/registry_checkpoint.py)
and GitCrab's Registry JWT and project REST endpoints. It measures the GitCrab
integration with a pinned upstream Distribution. The reference for the paired
benchmark remains [GitLab Registry v4.43.0-gitlab](../../../tools/e7/registry-service.sh)
and GitLab FOSS CE 19.6.2. Every paired leg stays blocked and the compatibility
credit is always zero.

## Run

Use a non-root Linux amd64 worker isolated from external traffic, Python 3.12,
PostgreSQL 17 tools, git, openssl, curl, a short private TMPDIR with at least
655 MiB free and a trusted GitCrab build. Unset DATABASE_URL, BASE_URL and
FORGE_REPOS. The driver accepts executable paths only. It takes the source
commit as a build declaration and verifies all three executable digests.

The Distribution and Skopeo pins are executable SHA-256 values in the driver.
The corresponding Debian trixie amd64 archives, validated using the signed
Debian package index, are listed below. Extract both in a private directory.
The driver never invokes a package manager, a system service or a Docker daemon.

| Archive | SHA-256 |
| --- | --- |
| `docker-registry_2.8.3+ds1-2+b8_amd64.deb` | `f0577a2581fbf090716d8bd57f14d0b25a25eba6c87c3a8c252ddbf1a6bd0470` |
| `skopeo_1.18.0+ds1-1+b5_amd64.deb` | `7ca44a3f31f3cddca9d9dc858029dd08c30faf6e93456753825509e6a59192e2` |

```bash
python3 -B scripts/compat.py run compat.benchmark.test_oci_local --timeout 90
python3 -B tests/compat/benchmark/oci_local.py \
    --binary "$bin" --binary-sha256 "$known_sha256" --source-sha "$build_commit" \
    --distribution "$tools/usr/bin/docker-registry" --skopeo "$tools/usr/bin/skopeo" \
    --out "$work/new-oci-control.json"
```

The output must be new and outside the checkout. Exit 0 requires the complete
local control, including the negative controls. Exit 2 leaves evidence of
the last attempted stage and fault class when the output could be opened.
The report excludes user tokens, signing keys, response bodies and raw logs.
Its stable field names are selectors within one dependent scenario. A failed
step stops its dependents.

## Evidence

The server and Registry each listen on loopback. Registry challenges point
to the disposable GitCrab issuer. Each Skopeo copy gets a clean home and
temporary credentials. The policy rejects other sources and permits only
this run's unsigned fixture directory or its exact local repository. HTTP
is local only. The generated images contain a text file and are never run.

| Selector | Checks |
| --- | --- |
| `aliased` | Developer pushes three tags in a private project. Two refer to one manifest. Reporter reads bytes, tag details and individual REST pages. Upload as Reporter and read as a removed member or outsider must fail. |
| `first` | Move latest, delete the retired digest and publish an amd64 and arm64 OCI index sharing the text layer. Read manifests by tag and digest, verify both deleted references are missing, check ranges on standalone image blobs and use Skopeo with all platforms and preserved digests. |
| `restart` | Restart GitCrab and Distribution against their initial state, keep PostgreSQL running, obtain fresh grants and repeat the reads and denials. Require identical summaries. |
| `recreated` | Push different content to the retired name. Its old digest must remain absent. Read the new data with a fresh client. |
| `first_outage`, `restart_outage` | Stop Distribution and hold its port without a listener. REST tag listing must return 503. |
| `missing_layer` | With Distribution stopped, duplicate the private filesystem tree and withhold the shared layer only in that copy. Require the exact manifest, a missing or failed blob request and a failed fresh Skopeo pull. Restart on the original and require a successful byte-for-byte pull. |

Unique bytes count distinct reachable manifest, index, config and layer bodies
after successful content checks. They exclude unreferenced objects, filesystem
overhead and Registry accounting. The REST offset pages and Registry tag cursor
are checked separately. Distribution 2.8.3 can ignore the limit and return the
entire tag list. In that case the report records `distribution_ignored_limit`
and blocks the Registry pagination claim. The [offline suite](test_oci_local.py)
also rejects stale REST metadata and false positives from repeated pages,
missing layers, wrong byte ranges or unrelated errors.

The blocked list covers outstanding work including Docker, the GitLab Registry
metadata database, public and cross-project cases, revocation of a previously
issued token, policies, cleanup, interrupted uploads and a cached client during
service loss. No restore, transfer, paired live comparison or performance
verification is inferred from this restart.
