# Exercise a private Registry restore on a hosted runner

A maintainer can run the [manual workflow](../../.github/workflows/registry-restore.yml) after merging the candidate into `main`.

```sh
gh workflow run registry-restore.yml --repo git-rust/git-crab --ref main
```

The Ubuntu 24.04 job builds the checked-out server and downloads Skopeo and nginx. It extracts the GitLab Registry binary from the pinned amd64 GitLab CE 19.6.2 image without starting the container. The [E7 binary check](../e7/registry-service.sh) verifies v4.43.0-gitlab. The live phase runs as an unprivileged user in a new network namespace with only loopback, an empty inherited environment and private temporary storage. It needs PostgreSQL 16, OpenSSL, Git, Python 3 and Linux network namespaces. No service addresses, credentials or uploads are configurable.

[The rehearsal](registry_lab.py) creates five local accounts, previews the private project `owner/demo` with ID 42, then pins the import to the `--dry-run` snapshot via `--expect-snapshot`. It checks the published Git repository with `--verify-target` against the same snapshot before testing the rejection of an enabled cleanup policy and importing a disabled policy and Rails repository ID 91. It grants the Reporter and Developer roles and removes a third membership before that user requests any bearer token. All client requests use a single TLS loopback origin. Skopeo publishes two images sharing a layer, moves `latest` from the first to the second and publishes a third revision that the owner deletes by digest.

After stopping writers, the job binds the [checkpoint](registry-checkpoint.md) to the run ID and attempt. It rejects a mismatched storage marker. On a damaged copy, the real Registry must still list both tags. Both Skopeo pulls must fail and each must receive a fresh HTTP 404 for the missing shared layer. On clean storage the client checks the JWT signature and exact scopes, verifies pulls by tag and digest, rejects unauthorized access and pushes a new tag. After an offline native backup and restore to new PostgreSQL and repository directories, it repeats those checks and verifies that the first probe tag survived.

Record the job URL, candidate SHA, executable digests, freeze ID, capture digest and final passing status from the job log. A failed stage gives no restore credit. To locate a failure, look up the logged function and line in `registry_lab.py` at that exact revision. Stage names come from a fixed list. Command arguments and exception details stay private. The account tokens, temporary keys, detailed service logs and images stay on the disposable runner.

This profile covers filesystem-backed Distribution storage. Its metadata sidecar and Distribution ID 8001 are synthetic. Database-backed registries, external bucket versions, existing bearer expiry and a production write freeze require separate evidence. The job does not run the full E8 exchange or enable cleanup.

The following commands check the guards offline with Python, Git and OpenSSL.

```sh
python3 -B tools/e8/test_registry_checkpoint.py
python3 -B tools/e8/test_registry_lab.py
```
