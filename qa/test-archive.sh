#!/usr/bin/env bash
# Validate before extraction, then install into a fresh Debian runtime.
set -euo pipefail
archive=$(realpath "${1:?archive version arch}")
version=${2:?version}
arch=${3:?architecture}
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
tmp=$(mktemp -d)
umask 022
image="gitcrab-archive:$(openssl rand -hex 10)"
trap 'rm -rf -- "$tmp"; docker image rm "$image" >/dev/null 2>&1 || true' EXIT
python3 deploy/archive.py "$archive" "$version" "$arch" "$(git rev-parse HEAD)" "$tmp"

docker build --target runtime -t "$image" .
docker build -t "$image" -f - "$tmp/gitcrab-v$version-linux-$arch" <<DOCKER
FROM $image
COPY bin/ /usr/local/bin/
COPY share/ /usr/share/
RUN test "\$(id -u)" != 0 && ldd /usr/local/bin/gitcrab
DOCKER
for cli in gitcrab forge-server; do
    actual=$(docker run --rm --entrypoint "$cli" "$image" --version)
    test "${actual##* }" = "$version"
done
GITCRAB_IMAGE=$image bash qa/test-image.sh
