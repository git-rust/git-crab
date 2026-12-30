#!/usr/bin/env bash
# Each E2E shard owns its source and runtime. Only the gem cache may be restored.
set -euo pipefail
umask 077
cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
source deploy/prepare-ce-qa.sh

[[ $# == 1 && $1 == /* ]] || exit 1
root=${1%/}
[[ -n $root && ! -L $root ]] || exit 1
if [[ -d $root ]]; then
    root=$(cd -P -- "$root" && pwd)
else
    parent=$(cd -P -- "$(dirname -- "$root")" && pwd)
    root=$parent/${root##*/}
fi
[[ $root != / && $root != "$PWD" && $root != "$PWD/"* ]] || exit 1
if [[ -d $root ]]; then
    [[ -O $root ]] || exit 1
    (
        shopt -s dotglob nullglob
        for item in "$root"/*; do
            [[ $item == "$root/gems" && -d $item && ! -L $item ]] || exit 1
        done
    )
    chmod 700 "$root"
else
    mkdir -m 700 "$root"
fi
prepare_qa e2e "$root"
