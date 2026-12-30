#!/usr/bin/env bash
source "$(dirname "$0")/env.sh"
source "$(dirname "$0")/slot.sh"
base=$(cd "$(dirname "$0")" && pwd)
[[ $# == 1 && ( $1 == import || $1 == verify ) ]] || exit 2
cd "$FBASE"
schema=$(source_sql -c 'SELECT max(version) FROM _sqlx_migrations WHERE success')
case $schema in
    28[4-9]|29[0-9]|30[0-9]|31[01]|31[5-9]|320) exit 0 ;;
    387) current=false ;;
    395) current=true ;;
    *) echo 'Unsupported SQLx history for identity recovery.' >&2; exit 1 ;;
esac
[[ $(<version) == "1-$E7_LABEL" ]]
require_parked_slot
snapshot=$(source_sql -v current="$current" -v map="$(<"$MAP")" -v links="$(<relations.json)" \
    -v g="$(<group.map)" -v label="$E7_LABEL" <<'SQL'
SET TIME ZONE 'UTC';
WITH people AS (
    SELECT a.username,a.api_id,n.id AS namespace,(r.target->>'id')::bigint AS uid,
           (r.target->>'namespace')::bigint AS parent,a.current_sign_in_at,a.last_sign_in_at,
           a.sign_ins_tracked_from_creation,a.account_confirmed_at,a.color_scheme_id,a.last_activity_on
\if :current
           ,a.updated_at AT TIME ZONE 'UTC' AS updated_at
\endif
    FROM accounts a
    JOIN namespaces n ON n.personal_owner=a.username AND n.kind='user' AND n.parent_id IS NULL
        AND n.full_path=a.username AND n.shared_runners_enabled AND NOT n.allow_descendants_override_disabled_shared_runners
    JOIN jsonb_to_recordset(:'links'::jsonb->'users') r(source jsonb,target jsonb)
        ON r.source->>'name'=a.username AND (r.source->>'id')::bigint=a.api_id
        AND (r.source->>'namespace')::bigint=n.id AND r.target->'id'=(:'map'::jsonb->'users'->a.username)
    WHERE NOT a.blocked AND a.color_scheme_id BETWEEN 1 AND 7
\if :current
      AND isfinite(a.updated_at) AND isfinite(a.created_at) AND a.updated_at>=a.created_at
\endif
      AND (a.last_sign_in_at IS NULL OR (a.current_sign_in_at IS NOT NULL AND a.last_sign_in_at<=a.current_sign_in_at))
      AND (NOT a.sign_ins_tracked_from_creation OR a.current_sign_in_at IS NULL OR a.last_sign_in_at IS NOT NULL)
), repos AS (
    SELECT p.id,p.name,a.parent,(r.target->>'id')::bigint AS pid,(r.target->>'project_namespace')::bigint AS own
    FROM projects p JOIN people a ON a.username=p.owner AND a.namespace=p.namespace_id
    JOIN jsonb_to_recordset(:'links'::jsonb->'projects') r(source jsonb,target jsonb)
        ON r.source->>'uuid'=p.id::text AND (r.source->>'namespace')::bigint=p.namespace_id
        AND r.source->>'path'=p.owner||'/'||p.name AND r.target->>'path'=r.source->>'path'
        AND (r.target->>'namespace')::bigint=a.parent AND (r.target->>'api_id')::bigint=p.api_id
        AND (:'map'::jsonb->'projects'->p.id::text) <@ r.target
    WHERE p.shared_runners_enabled AND p.name IN (:'label'||'-git',:'label'||'-registry',:'label'||'-ui',:'label'||'-ci')
), grants AS (
    SELECT p.pid,p.own,a.uid,creator.uid AS grantor,m.created_at,
           CASE m.role WHEN 'reader' THEN 20 WHEN 'writer' THEN 30 END AS level
    FROM members m JOIN people a ON a.username=m.username JOIN repos p ON p.id=m.project_id
    LEFT JOIN people creator ON creator.api_id=m.created_by_id
    WHERE (m.created_by_id IS NULL OR creator.uid IS NOT NULL) AND m.expires_at IS NULL
         AND m.role IN ('reader','writer') AND m.created_at IS NOT NULL
)
SELECT jsonb_build_object('users',(SELECT jsonb_agg(u ORDER BY api_id) FROM people u),
    'projects',(SELECT jsonb_agg(p ORDER BY pid) FROM repos p),
    'members',(SELECT jsonb_agg(m ORDER BY pid,uid) FROM grants m),'group',:'g'::jsonb)
FROM namespaces n
WHERE n.kind='group' AND n.id=(:'g'::jsonb->>'source')::bigint AND n.parent_id IS NULL
  AND n.deletion_marked_at IS NOT NULL AND n.full_path=(:'g'::jsonb->>'source_path')
  AND n.full_path=:'label'||'-team-deletion_scheduled-'||n.id
  AND :'g'::jsonb->>'target_path'=:'label'||'-team-deletion_scheduled-'||(:'g'::jsonb->>'target')
  AND n.shared_runners_enabled AND NOT n.allow_descendants_override_disabled_shared_runners
\if :current
  AND NOT EXISTS (SELECT FROM namespaces WHERE request_access_enabled IS NOT TRUE)
  AND NOT EXISTS (SELECT FROM projects WHERE request_access_enabled IS NOT TRUE
      OR remove_source_branch_after_merge IS NOT TRUE OR skip_branch_pipelines_for_mrs IS NOT FALSE
      OR group_runners_enabled IS NOT TRUE)
  AND NOT EXISTS (SELECT FROM membership_requests)
\endif
  AND :'links'::jsonb->'group'=:'g'::jsonb AND :'map'::jsonb->>'version'='1' AND :'links'::jsonb->>'version'='1'
  AND jsonb_array_length(:'links'::jsonb->'users')=4 AND jsonb_array_length(:'links'::jsonb->'projects')=4
  AND (SELECT count(*) FROM jsonb_object_keys(:'map'::jsonb->'users'))=4
  AND (SELECT count(*) FROM jsonb_object_keys(:'map'::jsonb->'projects'))=4
  AND (SELECT default_syntax_highlighting_theme FROM instance_settings WHERE singleton)=1
  AND (SELECT count(*) FROM accounts)=4 AND (SELECT count(*) FROM projects)=4 AND (SELECT count(*) FROM members)=4
  AND (SELECT count(*)=4 AND count(DISTINCT uid)=4 AND count(DISTINCT api_id)=4 FROM people)
  AND (SELECT count(*)=4 AND count(DISTINCT pid)=4 AND count(DISTINCT id)=4 FROM repos)
  AND (SELECT count(*)=4 AND count(DISTINCT (pid,uid))=4 FROM grants);
SQL
)
if [[ -z $snapshot ]]; then
    echo 'Incomplete identity mapping or unsupported account history, membership, theme or project policy.' >&2
    exit 1
fi
# Persist intent before the first write. A lost receipt may never turn verification into an update.
fresh=false
receipt=late-identity.sha256
if [[ ! -e $receipt ]]; then
    [[ $1 == import && ! -e ci-import.json && ! -e late-identity.started ]]
    (set -o noclobber; : > late-identity.started)
    fresh=true
fi
observed=$(target_sql -v snapshot="$snapshot" -v current="$current" -v fresh="$fresh" < "$base/late-identity.sql")
[[ $observed =~ ^[0-9a-f]{64}$ ]]
if [[ $fresh == true ]]; then
    printf '%s\n' "$observed" > "$receipt.new"
    mv "$receipt.new" "$receipt"
else
    cmp -s "$receipt" - <<<"$observed" || { echo 'Changed identity receipt.' >&2; exit 1; }
fi
