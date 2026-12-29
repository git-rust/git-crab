#!/usr/bin/env bash
# Root package setup on the fresh Ubuntu VM, before creating the lab user.
set -euo pipefail
umask 022
[[ $# == 1 && $EUID == 0 && $(dpkg --print-architecture) == amd64 ]]
grep -qx 'VERSION_CODENAME=noble' /etc/os-release
case $1 in smoke|compatibility|performance|full) ;; *) exit 2 ;; esac

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends ca-certificates curl git openssh-client openssl \
    jq python3 docker.io docker-compose-v2 iproute2 procps util-linux
docker compose version

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
fetch() {
    curl -q --proto '=https' --proto-redir '=https' -fsSL --retry 3 --max-time 300 "$1" -o "$work/$2"
    printf '%s  %s\n' "$3" "$work/$2" | sha256sum --check
}

# Ubuntu 24.04 ships PostgreSQL 16. The exchange restores CE into private PG17 clusters.
fetch https://www.postgresql.org/media/keys/ACCC4CF8.asc pgdg.asc \
    0144068502a1eddd2a0280ede10ef607d1ec592ce819940991203941564e8e76
install -d -m 755 /etc/apt/keyrings
install -m 644 "$work/pgdg.asc" /etc/apt/keyrings/pgdg.asc
echo 'deb [signed-by=/etc/apt/keyrings/pgdg.asc] https://apt.postgresql.org/pub/repos/apt noble-pgdg main' \
    > /etc/apt/sources.list.d/pgdg.list
apt-get update -qq
apt-get install -y --no-install-recommends postgresql-common
printf '\ncreate_main_cluster = false\n' >> /etc/postgresql-common/createcluster.conf
apt-get install -y --no-install-recommends postgresql-17 postgresql-client-17
[[ $1 != smoke ]] || exit 0

apt-get install -y --no-install-recommends build-essential pkg-config libssl-dev git-lfs xz-utils unzip
[[ $1 != compatibility ]] || exit 0

chrome=google-chrome-stable_159.0.8154.112-1_amd64.deb
fetch "https://dl.google.com/linux/chrome/deb/pool/main/g/google-chrome-stable/$chrome" "$chrome" \
    41145cd1d7b45a1e6138cb5dd57af3ceadd500693c011638c9befc8be8cede84
chmod 711 "$work"  # Let _apt read the public package.
apt-get install -y --no-install-recommends "$work/$chrome" fonts-liberation libnss3-tools \
    libyaml-dev libffi-dev libgmp-dev libpq-dev libcurl4-openssl-dev zlib1g-dev file
