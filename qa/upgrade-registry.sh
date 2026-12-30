#!/usr/bin/env bash
# Filesystem-backed Distribution. Its tag links, blobs and issuer are outside
# GitCrab's database and repository backup. Only the app sees the signing key.
set -euo pipefail

make_issuer() {
    openssl req -x509 -newkey rsa:2048 -sha256 -nodes -days 1 -subj /CN=rehearsal \
        -keyout "$work/issuer.key" -out "$work/issuer.crt" 2>"$work/openssl.log"
    tar -C "$work" -cf - issuer.key issuer.crt |
        external_files -i sh -ec '
            tar -C /issuer --no-same-owner -xf -
            cp /issuer/issuer.crt /store/
        '
}

start_registry() {
    docker run -d --name "$stack-registry" --network "$stack" --network-alias registry \
        -p 127.0.0.1::5000 -v "$stack-store:/var/lib/registry" --user 10001:10001 \
        -e REGISTRY_HTTP_RELATIVEURLS=true -e REGISTRY_AUTH=token \
        -e REGISTRY_AUTH_TOKEN_REALM="$base/jwt/auth" \
        -e REGISTRY_AUTH_TOKEN_SERVICE=container_registry \
        -e REGISTRY_AUTH_TOKEN_ISSUER=rehearsal \
        -e REGISTRY_AUTH_TOKEN_ROOTCERTBUNDLE=/var/lib/registry/issuer.crt \
        "$registry_image" >/dev/null
    registry="http://$(docker port "$stack-registry" 5000/tcp)"
    startup_probe "$registry/v2/" 401 /dev/null
}

registry_token() {
    fixture_http "$1" '/jwt/auth?service=container_registry&scope=repository:owner/saved:pull,push' |
        jq -er '"Authorization: Bearer " + (.token | strings)' > "$work/bearer"
}

oci() {
    local path=$1
    shift
    curl -q --noproxy '*' -fsS --max-time 20 -H "@$work/bearer" "$registry$path" "$@"
}

media=application/vnd.oci.image.manifest.v1+json
seed_registry() {
    local location
    registry_token owner
    printf '%s' '{"architecture":"amd64","os":"linux","rootfs":{"type":"layers","diff_ids":[]}}' > "$work/config"
    blob=sha256:$(sha256sum "$work/config" | cut -d' ' -f1)
    location=$(oci /v2/owner/saved/blobs/uploads/ -d '' -D - -o /dev/null |
        awk 'tolower($1)=="location:" {sub(/\r$/, "", $2); print $2}')
    [[ $location == /v2/owner/saved/blobs/uploads/*\?* ]]
    oci "$location&digest=$blob" -T "$work/config" -H 'Content-Type: application/octet-stream'
    jq -cn --arg media "$media" --arg digest "$blob" --argjson size "$(stat -c %s "$work/config")" \
        '{schemaVersion:2,mediaType:$media,config:{mediaType:"application/vnd.oci.image.config.v1+json",
          digest:$digest,size:$size},layers:[]}' > "$work/manifest"
    manifest=sha256:$(sha256sum "$work/manifest" | cut -d' ' -f1)
    oci /v2/owner/saved/manifests/snapshot -T "$work/manifest" -H "Content-Type: $media"
}

verify_registry() {
    registry_token reader
    local ref
    for ref in snapshot "$manifest"; do
        oci "/v2/owner/saved/manifests/$ref" -H "Accept: $media" | cmp "$work/manifest" -
    done
    oci "/v2/owner/saved/blobs/$blob" | cmp "$work/config" -
    registry_token outsider
    [[ $(curl -q --noproxy '*' -sS --max-time 10 -H "@$work/bearer" -H "Accept: $media" \
        -o /dev/null -w '%{http_code}' "$registry/v2/owner/saved/manifests/snapshot") == 401 ]]
}
