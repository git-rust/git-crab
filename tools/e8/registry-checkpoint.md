# Rehearse a nested Container Registry restore

This disposable profile complements the [E7 Registry workload](../e7/registry.sh) and the [E8 converter](forward-registry.sh). It uses two tags in `owner/demo/tools/cache`, a shared gzip layer, distinct configuration objects, the previous target of the moved `latest` tag and a deleted manifest. The ordinary E7 and E8 commands retain their existing workloads.

## Check storage offline

Use a private working directory outside the checkout. The fixture writes a synthetic Distribution v2 tree and separate metadata and store markers. Supply the checkpoint identity collected at the write freeze. The source instance, freeze ID, metadata location, blob location and backend must match at restore.

```bash
umask 077
work=$(mktemp -d)
identity=(--source-instance lab --freeze-id freeze-9 --metadata-store registry-db
          --blob-store registry-volume --backend filesystem)
bash tools/e7/registry.sh checkpoint-fixture --root "$work/source" "${identity[@]}" > "$work/receipt.json"
approved=$(jq -er .capture_sha256 "$work/receipt.json")
verify=("${identity[@]}" --approved-sha256 "$approved")
bash tools/e8/forward-registry.sh checkpoint-restore --root "$work/source" \
    --destination "$work/restored" "${verify[@]}"
bash tools/e8/forward-registry.sh checkpoint-verify --root "$work/restored" "${verify[@]}"
python3 -B tools/e8/test_registry_checkpoint.py
```

The destination must be new. A successful offline report has `status=storage_verified` and `client_verified=false`. The checks include current and historical tag links, manifest revisions, config and compressed layer digests, descriptor lengths and the uncompressed layer digest. The deletion check requires the old manifest to remain inaccessible by revision. The tests remove the shared layer while leaving both current tag links intact and require a blocked restore.

Use `--backend bucket` and a distinct blob-store ID to exercise a **local mirror** of bucket objects. Keep the actual bucket inventory, object versions and metadata database dump from the same freeze separately. This fixture uses a synthetic Distribution metadata sidecar and the filesystem layout. A database-backed deployment still needs its own isolated database restore and a fresh comparison of its repository IDs and revisions. Never use a Distribution ID as the Rails repository ID.

## Verify with a real OCI client

Only run this phase in a disposable, network-isolated lab. It adds one unique probe tag per phase. It never removes tags or enables cleanup. Keep source and target garbage collection and expiration jobs paused throughout the rehearsal.

1. Restore the private native project with numeric ID 42 and path `owner/demo`. Use the fixture's `registry-repositories.ndjson` with `import-project-policies --registry-repositories`. Check Rails repository ID 91 for `tools/cache`. The synthetic Distribution ID is 8001.
2. Start a fresh Registry with its filesystem root at `$work/restored/registry/blobs`. Follow [registry-service.sh](../e7/registry-service.sh) for the pinned binary and token settings. Keep the Registry service private. Route `/v2/` to it and `/jwt/auth` and `/api/v4/` to the native service through a single TLS loopback origin. Bind only to `127.0.0.1` and use a certificate with that IP in its subject alternative names. The token realm must be `https://127.0.0.1:PORT/jwt/auth` and the service must be `container_registry`.
3. Install Skopeo and OpenSSL in the isolated lab. Create a fresh mode-0600 JSON file outside Git with `isolated_fixture` set to true, `base` set to that HTTPS origin, `issuer`, `issuer_certificate` pointing to the trusted public signing certificate, and `ca_certificate` pointing to the private lab's public TLS CA certificate. Its `users` object holds the E7 `username` and `token` fields for distinct `owner`, `developer`, `reporter`, `outsider` and `revoked` accounts. Use an owner with API access. Grant the Developer pull and push, grant the Reporter pull, and remove the previously authorized revoked user from the project. Wait out any previously minted bearer token. Keep the revoked user's lab account active so a fresh scope request can be checked.
4. Check the first restore, then stop the native service, take its verified backup and restore it to independent storage. Keep the disposable Registry and the first probe tag. Reconfigure the issuer, certificates and private credentials for the restored service and run the second phase. The source checkpoint remains read-only in both checks.

```bash
client=(--root "$work/source" "${verify[@]}" --client-config "$work/client.json")
bash tools/e8/forward-registry.sh checkpoint-client "${client[@]}" --phase registry
# After the independent native restore
bash tools/e8/forward-registry.sh checkpoint-client "${client[@]}" --phase native
```

Require `client_verified=true` in both reports and the same approved capture digest. The client checks TLS trust, the Registry challenge, signed token issuer, subject, service, lifetime and exact repository actions. Skopeo copies each image by both tag and digest and compares every descriptor with the downloaded bytes. A Developer can publish a fresh tag. Reporter uploads and outsider, anonymous and revoked reads must fail. The second phase verifies that the first probe tag survived. If any check fails, keep cleanup paused and repeat with a fresh disposable target. Save only redacted results and approved digests as evidence.
