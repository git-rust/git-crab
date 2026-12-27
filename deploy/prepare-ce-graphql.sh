#!/usr/bin/env bash
# Fetch only public inputs. Neither the tests nor the compiler need a live server.
set -euo pipefail
work="$RUNNER_TEMP/paired-graphql"
pin=1d622aeef067af01274e9569ac3760c8c15c7e1d
mkdir -m700 "$work"
npm install --prefix "$work" --ignore-scripts --no-audit --no-fund --save-exact graphql@16.11.0
GRAPHQL_MODULE="$work/node_modules/graphql" node --test tests/compat/graphql_catalog.test.cjs
git init -q "$work/source"
git -C "$work/source" remote add origin https://gitlab.com/gitlab-org/gitlab-foss.git
git -C "$work/source" fetch --no-tags --depth=1 --filter=blob:none origin "$pin"
git -C "$work/source" sparse-checkout set --no-cone '*.graphql'
git -C "$work/source" checkout --detach "$pin"
test "$(git -C "$work/source" rev-parse HEAD)" = "$pin"
git -C "$work/source" remote remove origin
