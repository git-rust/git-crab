#!/usr/bin/env bash
source "$(dirname "$0")/env.sh"
base=$(cd "$(dirname "$0")" && pwd)
cd "$FBASE"
git_id=$(jq -er .id git.project)
ui_id=$(jq -er .id ui.project)
git_uuid=$(jq -er --argjson id "$git_id" '.projects|to_entries[]|select(.value.id==$id)|.key' "$MAP")
ui_uuid=$(jq -er --argjson id "$ui_id" '.projects|to_entries[]|select(.value.id==$id)|.key' "$MAP")
path=$(jq -er .path_with_namespace git.project)
as_git owner

wiki() {
    local wiki=$FBASE/repos/$git_uuid.git/forge-wiki.git
    local url=$CE_REVERSE_URL/$path.wiki.git
    local head remote
    head=$(source_sql -v project="$git_uuid" <<<"SELECT sha FROM wiki_commits WHERE project_id=:'project'::uuid")
    [[ $head == "$(git --git-dir="$wiki" rev-parse refs/heads/main)" ]]
    # Only export public Git refs. Forge hooks and settings never enter CE.
    remote=$(git ls-remote --refs "$url" refs/heads/main) || return 1
    if [[ -z $remote ]]; then
        git -c core.hooksPath=/dev/null --git-dir="$wiki" push -q "$url" refs/heads/main >&2
    fi
    remote=$(git ls-remote --refs "$url" refs/heads/main) || return 1
    [[ $remote == "$head"$'\trefs/heads/main' ]]
    local page
    page=$(source_sql -v project="$git_uuid" <<'SQL'
SELECT json_build_object('content',content,'format',format,'title',title,'slug',slug)
FROM wiki_edits WHERE project_id=:'project'::uuid AND file_path='Guide.md';
SQL
    )
    api reporter GET "projects/$git_id/wikis/Guide" |
        jq -e --argjson page "$page" '{title,content,format,slug}==$page' >/dev/null
}

snippet() {
    local src repo endpoint sid url
    src=$(source_sql -c "SELECT json_build_object('repo_id',repo_id,'title',title,'head',head,'description',description,'owner',owner)
        FROM snippets WHERE project_id='$git_uuid' AND visibility='private' AND file_paths='{demo.txt}'")
    repo=$FBASE/repos/$(jq -er .repo_id <<<"$src").git
    [[ $(git --git-dir="$repo" rev-parse refs/heads/main) == "$(jq -er .head <<<"$src")" ]]
    git --git-dir="$repo" show main:demo.txt >snippet.file
    endpoint=projects/$git_id/snippets
    if [[ $(api owner GET "$endpoint" | jq length) == 0 ]]; then
        jq --rawfile content snippet.file '{title,description,visibility:"private",files:[{file_path:"demo.txt",content:$content}]}' <<<"$src" |
            api owner POST "$endpoint" --json @- >/dev/null
    fi
    api owner GET "$endpoint" | jq -ce --argjson row "$src" 'select(length==1)|.[0]|
        select(.visibility=="private" and .title==$row.title and .author.username==$row.owner)' >snippet.json
    sid=$(jq -er .id snippet.json)
    api owner GET "$endpoint/$sid/raw" |cmp snippet.file - >&2
    url=$CE_REVERSE_URL/$path/snippets/$sid.git
    [[ $url == "$(jq -er .http_url_to_repo snippet.json)" ]]
    # CE initializes a new snippet ref on POST. Replace only this own bootstrap
    # commit, once, after matching the source filename, visibility and bytes.
    local expected current
    expected=$(jq -er .head <<<"$src")
    current=$(git ls-remote --refs "$url" refs/heads/main |cut -f1)
    if [[ $current != "$expected" ]]; then
        [[ $current =~ ^[0-9a-f]{40}$ && ! -s snippet.refs ]]
        git -c core.hooksPath=/dev/null --git-dir="$repo" push -q \
            --force-with-lease="refs/heads/main:$current" "$url" refs/heads/main >&2
    fi
    git ls-remote --refs "$url" refs/heads/main > snippet.refs
    [[ $(cut -f1 snippet.refs) == "$expected" ]]
    api owner GET "$endpoint/$sid/raw" |cmp snippet.file - >&2
    source "$base/../snippet-sequence.sh"
    restore_snippet_sequence source_sql target_sql "$FBASE/snippet-sequence.json"
    source "$base/../project-sequence.sh"
    restore_project_sequence source_sql forge target_sql ce "$FBASE/project-sequence"
    restore_project_sequence source_sql forge target_sql ce "$FBASE/saved-view-sequence" saved-view
}

release() {
    local src
    src=$(source_sql -c "SELECT json_build_object('tag_name',tag_name,'name',name,'description',description,
          'released_at',released_at,'commit',commit_sha) FROM project_releases WHERE project_id='$git_uuid' AND tag_name='v1'")
    if [[ $(api owner GET "projects/$git_id/releases" | jq length) == 0 ]]; then
        jq 'del(.commit)' <<<"$src" | api owner POST "projects/$git_id/releases" --json @- >/dev/null
    fi
    api reporter GET "projects/$git_id/releases/v1" |
        jq -e --argjson r "$src" '.tag_name==$r.tag_name and .commit.id==$r.commit and .name==$r.name and .description==$r.description' >/dev/null
}

board() {
    local name
    name=$(source_sql -c "SELECT name FROM project_boards WHERE project_id='$ui_uuid'")
    if ! api owner GET "projects/$ui_id/boards" |jq -e --arg n "$name" 'any(.[]; .name==$n)' >/dev/null; then
        jq -n --arg name "$name" '{name:$name}' |api owner POST "projects/$ui_id/boards" --json @- >/dev/null
    fi
    api owner GET "projects/$ui_id/boards" |jq -e --arg n "$name" 'length==1 and .[0].name==$n' >/dev/null
}

environment() {
    local src
    src=$(source_sql -c "SELECT json_build_object('name',name,'tier',tier) FROM ci_environments
               WHERE project_id='$git_uuid' AND state='available' AND external_url IS NULL")
    if [[ $(api reporter GET "projects/$git_id/environments" |jq length) == 0 ]]; then
        api developer POST "projects/$git_id/environments" --json "$src" >/dev/null
    fi
    api reporter GET "projects/$git_id/environments" |jq -e --argjson row "$src" \
      'length==1 and .[0].name==$row.name and .[0].state=="available"' >/dev/null
}

integration() {
    local properties
    properties=$(source_sql -c "SELECT json_build_object('uuid',i.project_id,'id',i.id,'encrypted',encode(i.properties,'hex'),
        'fingerprint',encode(k.fingerprint,'hex')) FROM integrations i CROSS JOIN ci_variable_key_state k
        WHERE i.project_id='$ui_uuid' AND i.slug='external-wiki' AND i.group_id IS NULL AND i.active AND NOT i.inherited" |
        node "$base/properties.cjs")
    api owner PUT "projects/$ui_id/integrations/external-wiki" --json "$properties" >/dev/null
    api owner GET "projects/$ui_id/integrations/external-wiki" |
        jq -e --argjson props "$properties" '.active and .properties.external_wiki_url==$props.external_wiki_url' >/dev/null
}

upload() {
    local sha url
    sha=$(source_sql -c "SELECT encode(sha256,'hex') FROM project_uploads WHERE filename='attachment.txt' AND project_id='$git_uuid'")
    source_sql -c "SELECT encode(string_agg(contents,''::bytea ORDER BY chunk_no),'base64') FROM project_upload_chunks c JOIN project_uploads u ON c.upload_id=u.id
        WHERE u.project_id='$git_uuid' AND u.filename='attachment.txt'" | base64 -d >attachment.txt
    [[ $(sha256sum <attachment.txt |cut -d' ' -f1) == "$sha" ]]
    if [[ ! -s upload.json ]]; then
        api owner POST "projects/$git_id/uploads" -F file=@attachment.txt >upload.json
    fi
    url=$(jq -er '.url|select(test("^/uploads/[a-f0-9]+/attachment.txt$"))' upload.json)
    api owner GET "projects/$git_id$url" |cmp - attachment.txt >&2
}

for action in "${@:-}"; do
    case "$action" in
        wiki|snippet|release|board|environment|integration|upload) "$action" ;;
        *) echo "Unsupported conversion stage" >&2; exit 1 ;;
    esac
    echo "$action matched" >&2
done
