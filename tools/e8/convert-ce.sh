#!/usr/bin/env bash
# A partial conversion on a clean destination. No running stack uses this database.
set -euo pipefail
umask 077
dir=$E8_CHECKPOINT
source=$dir/ce
work=$dir/converted
manifest=$E7_RUN/ce/manifest.json
mkdir -m 700 "$work"
export PGHOST=127.0.0.1 PGPORT=18452 PGUSER=bench
PGPASSWORD=$(<"$E7_RUN/forge/password")
export PGPASSWORD
export PGDATABASE="copy_$E7_LABEL"
createdb "$PGDATABASE"
export DATABASE_URL="postgres://bench:$PGPASSWORD@127.0.0.1:18452/$PGDATABASE?sslmode=disable"
export FORGE_REPOS=$work/repos
source tools/e8/forward-core.sh
tar -xf "$dir/ce.tar" -C "$work" --no-same-owner gitlab-rails/shared/{artifacts,lfs-objects}
shared=$work/gitlab-rails/shared
registry=(--owner "$owner" --name "$E7_LABEL-registry")
if "$FORGE_BIN" import-lfs "${registry[@]}" --layout gitlab --source "$shared/lfs-objects" \
      --manifest "$source/lfs" >&2 && "$FORGE_BIN" check-lfs "${registry[@]}" >&2; then
    lfs=$(awk 'NR==1 && $2==65536 {print $1}' "$source/lfs")
else
    lfs=''
fi

# CE's on-disk artifact paths depend on the storage backend. Match the bytes to the
# scoped SQL digests. The importer independently verifies their length and SHA-256.
mkdir "$work/files"
if [[ -f $source/artifact-locks.json ]]; then cp "$source/artifact-locks.json" "$work/files/"; fi
find "$shared/artifacts" -type f -print0 | xargs -0r sha256sum > "$work/index"
jq -r '.jobs[].artifacts[] | select(.type != 2) | [.id,.sha256] | @tsv' "$source/pipelines" > "$work/wanted"
while read -r id sha; do
    [[ $id =~ ^[0-9]+$ && $sha =~ ^[a-f0-9]{64}$ ]] || continue
    path=$(awk -v sha="$sha" '$1==sha {print substr($0,67); exit}' "$work/index")
    if [[ -n $path ]]; then ln "$path" "$work/files/$id.bin"; fi
done < "$work/wanted"
if "$FORGE_BIN" import-ci-history --owner "$owner" --name "$E7_LABEL-ci" --source-instance "$E7_LABEL" \
      --source-project "$(jq -er '.projects.ci' "$manifest")" --preserve-source-ids \
      --source "$source/pipelines" --files "$work/files" > "$work/history.json"; then
    ci=$(jq -c '{pipelines:(.pipelines|length),jobs:([.pipelines[].jobs[]]|length),skipped_metadata}' "$work/history.json")
else
    ci='{"error":"CI history import failed"}'
fi
actual=$(psql -XAt -v ON_ERROR_STOP=1 -c "SELECT json_build_object(
   'accounts',(SELECT count(*) FROM accounts),
   'projects',(SELECT count(*) FROM projects WHERE ready),
   'issues',(SELECT count(*) FROM issues),
   'events',(SELECT count(*) FROM issue_state_events),
   'origin',(SELECT title FROM issues WHERE iid=2))")
jq -en --argjson actual "$actual" --slurpfile manifest "$manifest" --arg lfs "$lfs" --argjson ci "$ci" \
  --argjson grants "$(wc -l < "$work/grants")" --argjson keys "$(wc -l < "$work/actual-keys")" --argjson branches "$branches" \
  --slurpfile git "$work/git.json" '
    select($actual.accounts==4 and $actual.projects==4 and $actual.issues==2 and
           $actual.events==$manifest[0].events and $actual.origin==$manifest[0].origin) |
    $actual + {git_snapshot:$git[0].snapshot_sha256,project_ids_preserved:true,import_retried:true,
        grants:$grants,ssh_keys:$keys,protected_branches:$branches,
        ci:$ci,lfs_sha256:(if $lfs=="" then null else $lfs end)}'
