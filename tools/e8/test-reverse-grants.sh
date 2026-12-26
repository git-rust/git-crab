#!/usr/bin/env bash
# The recovered role can still be active while it has a new expiry date.
set -euo pipefail
rows='[{"username":"owner","access_level":50,"expires_at":null},
       {"username":"reader","access_level":20,"expires_at":null}]'
grants() {
    jq -er --arg id 1 -f tools/e8/reverse/project-grants.jq
}
[[ $(grants <<<"$rows") == $'1\towner\t50\n1\treader\t20' ]]
for change in '.[1].expires_at="2099-12-31"' 'del(.[1].expires_at)' \
              '.[0].expires_at=false' '. + [.[1] | .expires_at="2099-12-31"]' '.=[]'; do
    altered=$(jq -ce "$change" <<<"$rows")
    if grants <<<"$altered" >/dev/null 2>&1; then
        echo 'Recovered project grant check accepted an invalid response' >&2
        exit 1
    fi
done
