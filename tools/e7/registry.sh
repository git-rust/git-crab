#!/usr/bin/env bash
# One private project. Developer publishes, Reporter downloads, outsider has no access.
set -euo pipefail
umask 077
export LC_ALL=C

# The offline checkpoint fixture does not need the paired benchmark or credentials.
if [[ ${1:-} == checkpoint-fixture ]]; then
    shift
    exec python3 "$(dirname "$0")/../e8/registry_checkpoint.py" fixture "$@"
fi

die() { echo "registry: $*" >&2; exit 1; }
[[ $E7_BASE =~ ^https?://127\.0\.0\.1:[0-9]+$ ]] || die 'expected loopback origin'
[[ $E7_LABEL =~ ^e7[a-f0-9]{8}$ ]] || die 'bad run label'
dir=$E7_ROOT/registry
project=$E7_LABEL-registry
api=$E7_BASE/api/v4/projects

if [[ $1 == cleanup && ! -s $dir/project ]]; then exit; fi
cd "$dir"
declare -A pat basic uid
for role in owner developer reporter outsider; do
    pat[$role]="PRIVATE-TOKEN: $(jq -er --arg r "$role" '.[$r].token' "$E7_CREDS")"
    basic[$role]="Authorization: Basic $(jq -er --arg r "$role" '.[$r] | [.username,.token] | join(":") | @base64' "$E7_CREDS")"
    uid[$role]=$(jq -er --arg r "$role" '.[$r].id | tonumber' "$E7_CREDS")
done
path=$(jq -er '.owner.username' "$E7_CREDS")/$project
manifest_type=application/vnd.oci.image.manifest.v1+json
image=$E7_BASE/v2/$path
op=

# Read credentials on stdin, never follow a registry-supplied URL to another host.
request() {
    local expected=$1 url=$2 auth=$3
    shift 3
    code=$(curl -q -sS --noproxy '*' --cacert "$E7_CA" --max-time 30 --header @- \
        -D headers -o response -w '%{response_code}' "$url" "$@" <<<"$auth")
    [[ $code == "$expected" ]] || die "${op:-request} expected HTTP $expected, got $code"
}

prepare() {
    request 201 "$api" "${pat[owner]}" --json "{\"name\":\"$project\",\"visibility\":\"private\",\"auto_devops_enabled\":false}"
    jq -er --arg path "$path" 'select(.visibility == "private" and .path_with_namespace == $path) | .id' response > project
    local members=$api/$(<project)/members
    request 201 "$members" "${pat[owner]}" --json "{\"user_id\":${uid[developer]},\"access_level\":30}"
    request 201 "$members" "${pat[owner]}" --json "{\"user_id\":${uid[reporter]},\"access_level\":20}"
}

digest() { printf 'sha256:%s' "$(sha256sum < "$1" | cut -d' ' -f1)"; }

# The version seeds a different 64 KiB payload for every push, equal on both servers.
fixture() {
    tag=$1
    package=$generic/$tag/payload.bin
    openssl dgst -shake256 -xoflen 65536 -binary <<<"forge-e7-$tag" > payload.bin
    tar --format=ustar --mtime=@0 --owner=0 --group=0 --mode=0644 -cf layer.tar payload.bin
    gzip -n -c layer.tar > layer
    printf '{"architecture":"amd64","os":"linux","rootfs":{"type":"layers","diff_ids":["%s"]}}' \
        "$(digest layer.tar)" > config
    config_id=$(digest config)
    layer_id=$(digest layer)
    printf '{"schemaVersion":2,"mediaType":"%s","config":{"mediaType":"application/vnd.oci.image.config.v1+json","digest":"%s","size":%s},"layers":[{"mediaType":"application/vnd.oci.image.layer.v1.tar+gzip","digest":"%s","size":%s}]}' \
        "$manifest_type" "$config_id" "$(stat -c%s config)" "$layer_id" "$(stat -c%s layer)" > manifest
    manifest_id=$(digest manifest)
    bytes=$(stat -c%s config layer manifest | awk '{n+=$1} END{print n}')
}

authorize() {
    request 200 "$E7_BASE/jwt/auth?service=container_registry&scope=repository:$path:pull,push" "${basic[$1]}"
    jwt="Authorization: Bearer $(jq -er .token response)"
    : > response
}

check_digest() {
    grep -Fiqx "Docker-Content-Digest: $1"$'\r' headers || die 'wrong OCI digest'
}

upload_blob() {
    local location
    request 202 "$image/blobs/uploads/" "$jwt" -X POST -d ''
    location=$(sed -n 's/^Location: \(.*\)\r$/\1/ip' headers)
    [[ $location == "/v2/$path/blobs/uploads/"*'?'* ]] || die 'unexpected upload location'
    request 201 "$E7_BASE$location&digest=$2" "$jwt" -H 'Content-Type: application/octet-stream' -T "$1"
    check_digest "$2"
}

push_image() {
    authorize developer
    upload_blob config "$config_id"
    upload_blob layer "$layer_id"
    request 201 "$image/manifests/$tag" "$jwt" -H "Content-Type: $manifest_type" -T manifest
    check_digest "$manifest_id"
}

pull_image() {
    authorize reporter
    request 200 "$image/manifests/$tag" "$jwt" -H "Accept: $manifest_type"
    check_digest "$manifest_id"
    cmp response manifest >&2
    request 200 "$image/blobs/$config_id" "$jwt"
    check_digest "$config_id"
    cmp response config >&2
    request 200 "$image/blobs/$layer_id" "$jwt"
    check_digest "$layer_id"
    cmp response layer >&2
}

read_release() {
    fixture "$1"
    request 200 "$package" "${pat[reporter]}"
    cmp response payload.bin >&2
    pull_image
}

check_outsider() {
    authorize outsider
    request 401 "$image/manifests/$tag" "$jwt" -H "Accept: $manifest_type"
    request 401 "$image/blobs/$layer_id" "$jwt"
    request 404 "$package" "${pat[outsider]}"
}

inherit() {
    local source=$E7_ROOT/source.json
    [[ $E8_REPLAY == 1 && ! -e last ]]
    read_release 1.0.1
    [[ $(jq -er .registry.tag "$source") == 1.0.100 ]]
    read_release 1.0.100
    [[ $(digest payload.bin) == "$(jq -er .registry.file "$source")" ]]
    [[ $manifest_id == "$(jq -er .registry.manifest "$source")" ]]
    request 404 "$generic/3.0.1/payload.bin" "${pat[reporter]}"
    request 404 "$image/manifests/3.0.1" "$jwt" -H "Accept: $manifest_type"
    check_outsider
}

record() {
    local us=$((${EPOCHREALTIME/./} - started))
    printf '{"op":"%s","ms":%d.%03d,"ok":%s,"bytes":%d,"start_us":%d}\n' "$op" "$((us/1000))" "$((us%1000))" "$1" "$size" "$started"
    op=
}

# A fast registry must not run through all its pulls while its peer is
# still publishing. Only time the operation, never the barrier.
begin() {
    local step=$i-$1 peer_step
    if [[ -n ${E7_BARRIER:-} ]]; then
        echo "$step" >&8
        read -r -t 45 peer_step <&9 || die 'registry peer timed out'
        [[ $peer_step == "$step" ]] || die 'registry peers out of sync'
    fi
    op=$1 started=${EPOCHREALTIME/./}
}

run() {
    local version peer=ce
    if [[ -n ${E7_BARRIER:-} ]]; then
        if [[ $E7_SIDE == ce ]]; then peer=forge; fi
        exec 8<>"$E7_BARRIER-$E7_SIDE" 9<>"$E7_BARRIER-$peer"
    fi
    case "$E7_ROUND" in
        warm) version=0 ;;
        load) version=1 ;;
        switch) version=2 ;;
        *) die 'bad round' ;;
    esac
    if [[ ${E8_REPLAY:-} == 1 ]]; then version=$((version+3)); fi
    trap 'if [[ -n $op ]]; then record false; fi' EXIT
    for ((i=1; i<=E7_N; i++)); do
        fixture "$version.0.$i"
        size=65536
        begin registry.generic.publish
        request 201 "$package" "${pat[developer]}" -H 'Content-Type: application/octet-stream' -T payload.bin
        record true
        begin registry.generic.download
        request 200 "$package" "${pat[reporter]}"
        cmp response payload.bin >&2
        record true
        size=$bytes
        begin registry.oci.push
        push_image
        record true
        begin registry.oci.pull
        pull_image
        record true
        echo "$tag" > last
    done
}

verify() {
    request 401 "$E7_BASE/v2/" ''
    grep -Fiq "realm=\"$E7_BASE/jwt/auth\"" headers
    grep -Fiq 'service="container_registry"' headers
    # Re-read the first measured release after switching, as well as the latest.
    read_release 1.0.1
    if [[ ${E8_REPLAY:-} == 1 ]]; then
        read_release 1.0.100
        read_release 4.0.1
    fi
    read_release "$(<last)"
    request 401 "$image/blobs/uploads/" "$jwt" -d ''
    check_outsider
    request 403 "$generic/9.0.0/denied.bin" "${pat[reporter]}" -T payload.bin
    request 404 "$generic/9.0.0/denied.bin" "${pat[owner]}"
    jq -cn --arg tag "$tag" --arg digest "$manifest_id" --arg file "$(digest payload.bin)" \
        '{op:"registry",tag:$tag,manifest:$digest,file:$file,first_release_verified:true,
          reporter_publish:{generic:403,oci:401},outsider_read:{generic:404,oci:401}}'
}

if [[ $1 == prepare ]]; then prepare; exit; fi
id=$(<project)
[[ $id =~ ^[0-9]+$ ]]
generic=$api/$id/packages/generic/demo
case "$1" in
    run|verify|inherit) "$1" ;;
    cleanup)
        if [[ ${E8_REPLAY:-} == 1 ]]; then exit; fi
        request 200 "$api/$id" "${pat[owner]}"
        jq -e --arg path "$path" '.path_with_namespace == $path' response >/dev/null
        request 202 "$api/$id" "${pat[owner]}" -X DELETE
        : > project ;;
    *) exit 2 ;;
esac
