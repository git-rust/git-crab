#!/usr/bin/env bash
# The offline source is a trusted synthetic E8 export. Never ingest third-party
# SQL, archives or credentials. Restores are private and read-only after loading.
source "$(dirname "$0")/env.sh"
base=$(cd "$(dirname "$0")" && pwd)
source "$base/early-state.sh"
source "$base/late-state.sh"
[[ $PGHOST == "$FBASE" && $PGPORT =~ ^[0-9]+$ && $PGUSER == bench && $PGDATABASE == postgres ]]
cd "$FBASE"
(
    cd "$CHECKPOINT"
    grep -E '  (\./)?forge.tar$' SHA256SUMS | sha256sum --quiet -c -
    cd direct
    grep -E '  (\./)?forge.sql$' SHA256SUMS | sha256sum --quiet -c -
)
sha256sum "$CHECKPOINT/direct/forge.sql" "$CHECKPOINT/forge.tar" >source.sha.new
if [[ ${1:-} == restore ]]; then
    [[ ! -e db && ! -e repos && ! -e source.sha ]]
    unset PGOPTIONS
    initdb -U bench -D db --locale=C.UTF-8 -A trust >initdb.log
    pg_ctl -D db -o "-h '' -p $PGPORT -k $PGHOST" -w -l pg.log start >&2
    source_sql -f "$CHECKPOINT/direct/forge.sql" >restore.log
    tar --no-same-owner -xf "$CHECKPOINT/forge.tar"
    export PGOPTIONS='-c default_transaction_read_only=on'
    mv source.sha.new source.sha
fi
if [[ ${1:-} != restore ]]; then cmp source.sha.new source.sha >&2; fi
data_directory=$(source_sql -c 'SHOW data_directory')
[[ $data_directory == "$FBASE/db" ]]
schema=$(source_sql -c 'SELECT max(version) FROM _sqlx_migrations WHERE success')
failed_migrations=$(source_sql -c 'SELECT count(*) FROM _sqlx_migrations WHERE NOT success')
[[ $failed_migrations == 0 ]]
standalone_required=0
if [[ $schema == 387 || $schema == 395 ]]; then
    standalone_required=1
    (cd "$CHECKPOINT" && grep -E '^[0-9a-f]{64}  forge-deliveries[.]json$' SHA256SUMS | sha256sum --quiet -c -)
fi
git_id=$(source_sql -v name="$E7_LABEL-git" <<<"SELECT id FROM public.projects WHERE name=:'name'")
[[ $git_id =~ ^[0-9a-f-]{36}$ ]]
wiki_head=
if (( schema >= 319 )); then
    check_schema_version "$schema"
    wiki_dir=$FBASE/repos/$git_id.git/forge-wiki.git
    wiki_head=$(git --git-dir="$wiki_dir" rev-parse --verify 'refs/heads/main^{commit}')
    git --git-dir="$wiki_dir" cat-file blob "$wiki_head:Guide.md" | cmp - <(printf %s 'Review steps') >&2
fi
migration_count=$(check_schema "$base/../../../migrations" "$schema" "$git_id" "$wiki_head") || exit 1
if (( schema >= 300 )); then
    # The synthetic exchange does not replay issue start dates.
    [[ $(source_sql -c 'SELECT count(*) FROM issues WHERE start_date IS NOT NULL') == 0 ]] || {
        echo 'Issue start dates cannot be restored by this exchange' >&2
        exit 1
    }
fi
if (( schema >= 285 )); then
    # Inherited LFS must remain enabled for all four repositories.
    [[ $(source_sql -c 'SELECT count(*) FROM projects p JOIN namespaces n ON n.id=p.namespace_id
         WHERE n.lfs_enabled IS TRUE AND p.lfs_enabled IS NOT FALSE AND forge_lfs_enabled(p.id) IS TRUE') == 4 ]]
fi
# Non-empty tables outside the fixture (including custom emoji and active
# project shares) must fail the inventory comparison below.
sed "s/^_sqlx_migrations|258$/_sqlx_migrations|$migration_count/" "$base/shape.v1" >expected.counts
if (( schema >= 321 )); then
    capture_daily_fetches "${1:-}"
    rows=$(source_sql -c 'SELECT count(*) FROM public.project_daily_fetches')
    if (( rows )); then echo "project_daily_fetches|$rows" >>expected.counts; fi
fi
if (( schema >= 356 )); then echo 'delivery_effects|2' >>expected.counts; fi
# Only 297+ records the marker's one real title edit. A second event,
# a different author or an unsupported description edit fails the inventory.
echo null > issue-edit
if (( schema >= 297 )); then
    source_sql -v label="$E7_LABEL" <<'SQL' >issue-edit
SELECT json_build_object('issue',i.id,'iid',i.iid,'author',e.author,
    'old_title',e.old_title,'new_title',e.new_title,
    'created_at',to_char(e.created_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
FROM issue_edit_events e JOIN issues i ON i.id=e.issue_id JOIN projects p ON p.id=i.project_id
WHERE p.name=:'label'||'-ui' AND i.title=:'label'||'-forge' AND e.author=i.author AND e.author=p.owner
    AND e.old_title='Origin pending' AND e.new_title=i.title
    AND isfinite(e.created_at) AND e.created_at>=i.created_at;
SQL
    jq -es 'length==1 and .[0].issue>0 and .[0].iid>0' issue-edit >/dev/null
    echo 'issue_edit_events|1' >>expected.counts
fi
# A completed measurement replaces a queued job. A later write may also
# leave an old measurement alongside a pending refresh.
git_dir=$FBASE/repos/$git_id.git
head=$(git --git-dir="$git_dir" rev-parse --verify refs/heads/main)
[[ -z $(git --git-dir="$git_dir" for-each-ref "refs/heads/$E7_LABEL-granted") ]]
# Only newer runs start the second pipeline from a pushed ref. Check the
# frozen Git objects independently of the push receipt and pipeline rows.
ci_id=$(source_sql -c "SELECT id FROM projects WHERE name='$E7_LABEL-ci'")
[[ $ci_id =~ ^[0-9a-f-]{36}$ ]]
ci_dir=$FBASE/repos/$ci_id.git
ci_head=$(git --git-dir="$ci_dir" rev-parse --verify refs/heads/main)
ci_push=0
if (( standalone_required )); then
    jq -e --arg sha "$ci_head" '.[1].commit_sha==$sha' "$CHECKPOINT/forge-deliveries.json" >/dev/null
    ci_push=1
fi
if [[ -n ${E8_A:-} ]]; then
    ci_push=$(jq -er --arg head "$ci_head" '.rounds.A.state.forge |
        if .supplemental | has("standalone_push") then
            select(.ci.sha==$head and .supplemental.standalone_push.passed==true and
                   .supplemental.standalone_push.branch=="e8-proof-a" and
                   .supplemental.standalone_push.source=="push" and .supplemental.standalone_push.iid==2 and
                   .supplemental.standalone_push.deliveries==1 and
                   .supplemental.standalone_push.sha==$head) | 1
        else 0 end' "$E8_A")
fi
[[ $standalone_required == 0 || $ci_push == 1 ]]
if (( ci_push )); then
    [[ $(git --git-dir="$ci_dir" rev-parse --verify refs/heads/e8-proof-a) == "$ci_head" ]]
else
    [[ -z $(git --git-dir="$ci_dir" for-each-ref refs/heads/e8-proof-a) ]]
fi
source_sql -v label="$E7_LABEL" -v head="$head" -v ci_head="$ci_head" -v ci_push="$ci_push" \
    -f "$base/repository-state.sql" >>expected.counts
source "$base/../revoke-record.sh"
capture_revoked forge source_sql revoked-pat
if [[ -s revoked-pat ]]; then echo 'personal_access_tokens|1' >>expected.counts; fi
source "$base/../callouts.sh"
callout_rows forge source_sql > callouts
if [[ $(<callouts) != '[]' ]]; then
    echo "user_callout_dismissals|$(jq -er length callouts)" >>expected.counts
fi
# Older captures predate the role-specific browser pass or the CI README.
git_visit=0
if (( schema >= 286 )); then git_visit=1; fi
ci_visit=$standalone_required
if [[ -n ${E8_A:-} ]]; then
    ci_visit=$(jq -er '.rounds.A.state.forge.supplemental |
        if has("standalone_readme") then select(.standalone_readme.passed==true) | 1
        else 0 end' "$E8_A")
fi
# On a slow host, the Owner can return to the UI project after the
# 15-minute deduplication interval. Account for every such visit.
[[ $standalone_required == 0 || $ci_visit == 1 ]]
visits=$(visit_table "$schema")
source_sql -v visits="$visits" -v label="$E7_LABEL" -v git="$git_visit" -v ci="$ci_visit" <<'SQL' | grep -E "^${visits}[|][1-9][0-9]*$" >>expected.counts
WITH history AS (
    SELECT v.username, p.name, p.owner, v.visited_at,
        lag(v.visited_at) OVER (PARTITION BY v.username,v.project_id ORDER BY v.visited_at) AS previous
    FROM :"visits" v JOIN projects p ON p.id=v.project_id
)
SELECT :'visits', count(*) FROM history
HAVING bool_and(isfinite(visited_at) AND (previous IS NULL OR visited_at-previous>interval '15 minutes'))
    AND count(*) FILTER (WHERE name=:'label'||'-ui' AND username=owner) BETWEEN 1 AND 23
    AND count(*)=count(*) FILTER (WHERE name=:'label'||'-ui' AND username=owner) + 2*:'git'::int + :'ci'::int
    AND count(*) FILTER (WHERE name=:'label'||'-ci' AND username=owner)=:'ci'
    AND count(*) FILTER (WHERE name=:'label'||'-git' AND username LIKE '%reporter')=:'git'
    AND count(*) FILTER (WHERE name=:'label'||'-git' AND username LIKE '%developer')=:'git';
SQL
LC_ALL=C sort -o expected.counts expected.counts
source_inventory >source.counts
cmp source.counts expected.counts >&2
source_sql -c "SELECT title FROM issues WHERE title LIKE '%-forge' OR title LIKE '%-ce'" >origin
[[ $(<origin) == "$E7_LABEL-forge" ]]
[[ $(source_sql -c 'SELECT count(*) FROM instance_settings WHERE signup_enabled AND can_create_group
    AND top_level_group_creation_enabled AND default_projects_limit=100000 AND minimum_password_length=8
    AND deletion_adjourned_period=30') == 1 ]]
# Resolve the required LFS object from the Git pointer rather than a request log.
uuid=$(source_sql -c "SELECT id FROM projects WHERE name='$E7_LABEL-registry'")
[[ $uuid =~ ^[0-9a-f-]{36}$ ]]
repo=$FBASE/repos/$uuid.git
oid=$(git --git-dir="$repo" show main:payload.bin | awk '/^oid sha256:/ {print substr($2,8)}')
[[ $oid =~ ^[a-f0-9]{64}$ ]]
[[ $(sha256sum <"$repo/forge-lfs/${oid:0:2}/${oid:2}" |cut -d' ' -f1) == "$oid" ]]
if [[ ${1:-} == restore || ${1:-} == source-only ]]; then exit 0; fi
[[ $(docker port "$CE_REVERSE_CONTAINER" 8080/tcp) == "${CE_REVERSE_URL#http://}" ]]
api admin GET version | jq -e '.version=="19.6.2" and .revision=="1d622aeef06"' >/dev/null
