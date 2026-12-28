#!/usr/bin/env bash
# Exercise the actual E8 receipt filter with synthetic SQL rows and API maps.
set -euo pipefail
umask 077
root=$(mktemp -d "${TMPDIR:-/tmp}/e8-links.XXXXXXXX")
trap 'rm -rf -- "$root"' EXIT
cp tools/e8/reverse/relations.sh "$root/"
cd "$root"
cat > env.sh <<'STUB'
set -euo pipefail
FBASE=$PWD MAP=$PWD/map.json E7_LABEL=e712345678
source_sql() {
    if [[ $# == 0 ]]; then
        cat fixture.source
    else
        echo sha
        return "${REVIEW_HEAD_STATUS:-0}"
    fi
}
target_sql() { cat fixture.target; }
STUB

cat > fixture.source <<'JSON'
{"users":[{"name":"owner","namespace":1},{"name":"dev"},{"name":"reader"},{"name":"other"}],
 "keys":[{"name":"owner","title":"a"},{"name":"owner","title":"b"},{"name":"owner","title":"c"}],
 "release":{"id":1,"author":"owner","project":"git","sha":"sha"},
 "upload":{"id":2,"owner":"owner","project":"git"},
 "snippet":{"id":3,"owner":"owner","project":"git"},
 "board":{"id":4,"project":"ui","name":"board"},
 "environment":{"id":5,"project":"ci","name":"test"},
 "opened":{"id":6,"review":11,"actor":"dev"},"version":{"id":7,"review":11}}
JSON
cat > fixture.target <<'JSON'
{"users":{"owner":{"id":21,"namespace":42},"dev":{"id":22},"reader":{"id":23},"other":{"id":24}},
 "keys":{"a":{"user_id":21},"b":{"user_id":21},"c":{"user_id":21}},
 "release":{"id":11,"author":21,"project":42,"sha":"sha"},
 "upload":{"id":12,"owner":21,"project":42},
 "board":{"id":14,"project":44,"name":"board"},
 "environment":{"id":15,"project":45,"name":"test"},
 "opened":{"id":16,"review":23,"actor":22},"version":{"id":17,"review":23}}
JSON
echo '{"id":12}' > upload.json
echo '{"id":13,"author":{"id":21},"project_id":42}' > snippet.json
echo '{"source":11,"target":23}' > review-map
echo '{}' > review-note-map
echo '[{},{},{}]' > issue-map
echo '{}' > group.map

edit() {
    jq -e "$2" "$1" > edited
    mv edited "$1"
}
id=42
for kind in git registry ui ci; do
    name=e712345678-$kind
    path=owner/$name
    echo "{\"$kind\":{\"id\":$id,\"path\":\"$path\",\"api_id\":$((id+100)),\"namespace\":42,\"kind\":\"$name\"}}" > "$kind.map"
    echo "{\"id\":$id,\"path_with_namespace\":\"$path\",\"namespace\":{\"id\":42}}" > "$kind.project"
    edit fixture.source ".projects += [{uuid:\"$kind\",path:\"$path\",namespace:1,api_id:$((id+100))}]"
    edit fixture.target ".projects[\"$id\"] = {namespace:42,own:$((id+20)),path:\"$path\"}"
    printf '%s\t%s\t%s\n' "$kind" "$id" "$path" >> projects
    ((id+=1))
done
jq -s '{version:1,users:{owner:21,dev:22,reader:23,other:24},projects:add}' \
    git.map registry.map ui.map ci.map >map.json
bash relations.sh
cp relations.json original
jq -e 'all(.projects[]; (.source|has("api_id")|not) and .target.api_id==.target.id+100 and
       .target.project_namespace==.target.id+20)' original >/dev/null
bash relations.sh
cmp original relations.json

reject() {
    for stage in first retry; do
        if [[ $stage == first ]]; then rm -f relations.json; else cp original relations.json; fi
        if bash relations.sh >/dev/null 2>&1; then
            echo "Accepted inconsistent $1 on $stage" >&2
            exit 1
        fi
        if [[ $stage == first ]]; then [[ ! -e relations.json ]]; else cmp original relations.json; fi
    done
}
# A printed SHA is insufficient when the query fails. Keep any previous receipt.
REVIEW_HEAD_STATUS=3 reject 'review head after a failed SQL read'
for change in 'git.map .git.namespace=1' 'ui.project .id=42' 'ci.project .namespace.id=45' \
              'registry.project .path_with_namespace="owner/stale"' 'map.json .projects.git.api_id=999' \
              'fixture.source .projects[0].api_id=999' 'fixture.target .projects["42"].path="owner/stale"'; do
    file=${change%% *}
    cp "$file" good
    edit "$file" "${change#* }"
    reject "$file"
    mv good "$file"
done
edit git.map '.git.project_namespace=999'
edit map.json '.projects.git.project_namespace=999'
reject 'both maps with the same stale project namespace'
edit git.map 'del(.git.project_namespace)'
edit map.json 'del(.projects.git.project_namespace)'
printf 'git\t42\towner/stale\n' >>projects
reject projects
echo 'Verified project map consistency on initial E8 recovery and retry.'
