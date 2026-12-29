# shellcheck shell=bash
# SQLx 321–341. Empty tables must still have the columns used by this replay.
check_early_state() {
    local version=$1 i rejected query='SELECT NULL::integer WHERE false'
    (( version >= 321 )) || return 0
    local -a unsupported=(
        # CE stores integer counts. Keep the comparison in bigint until insertion.
        [321]="SELECT 1 WHERE pg_typeof((SELECT fetches FROM public.project_daily_fetches LIMIT 0))<>'bigint'::regtype
                  OR pg_typeof((SELECT day FROM public.project_daily_fetches LIMIT 0))<>'date'::regtype
               UNION ALL SELECT 1 FROM public.project_daily_fetches f
               WHERE f.fetches IS NULL OR f.fetches NOT BETWEEN 1 AND 2147483647
                  OR f.day IS NULL OR NOT isfinite(f.day)
                  OR f.day > (now() AT TIME ZONE 'UTC')::date
                  OR NOT EXISTS (SELECT FROM public.projects p WHERE p.id=f.project_id)"
        [322]='SELECT source_id, invited_id, group_access, expires_at FROM public.group_group_links'
        # E7 creates its comment after 323. A legacy GraphQL alias cannot be
        # represented by the single REST ID recorded by reviews.sh.
        [323]='WITH notes AS (
                   SELECT id FROM public.issue_notes UNION ALL SELECT id FROM public.wiki_notes
                   UNION ALL SELECT id FROM public.issue_edit_events
                   UNION ALL SELECT id FROM public.review_comments
               )
               SELECT 1 FROM public.review_comments WHERE legacy_graphql_id IS NOT NULL
               UNION ALL SELECT 1 FROM notes GROUP BY id HAVING id<=0 OR count(*)>1
               UNION ALL SELECT 1 FROM public.issue_notes_id_seq
                 WHERE last_value-(NOT is_called)::int < (SELECT max(id) FROM notes)
                    OR (is_called AND last_value=9223372036854775807)'
        [324]='SELECT freeze_start, freeze_end, cron_timezone FROM public.ci_freeze_periods'
        [325]='SELECT 1 FROM public.project_topic_ids
               UNION ALL SELECT 1 FROM public.projects WHERE cardinality(topics) IS DISTINCT FROM 0'
        [326]="SELECT FROM public.projects WHERE feature_flags_minimum_role IS DISTINCT FROM 'developer'"
        [327]='SELECT last_iid FROM public.feature_flag_user_list_counters
               UNION ALL SELECT iid FROM public.feature_flag_user_lists'
        [328]='SELECT id FROM public.project_feature_flags
               UNION ALL SELECT flag_id FROM public.feature_flag_strategies
               UNION ALL SELECT strategy_id FROM public.feature_flag_scopes'
        [330]='SELECT note_id FROM public.issue_note_awards'
        [331]='SELECT snippet_id FROM public.snippet_awards UNION ALL SELECT note_id FROM public.snippet_note_awards'
        [332]='SELECT queued_at, completed_at FROM public.review_rebases'
        [338]='SELECT FROM public.project_uploads
               WHERE project_id IS NULL OR group_id IS NOT NULL OR internal_issue_id IS NOT NULL'
        [339]='SELECT project_id, group_id FROM public.badges'
        [340]='SELECT imported FROM public.issue_designs'
        [341]='SELECT description_provided FROM public.project_labels'
    )
    for i in "${!unsupported[@]}"; do
        (( i <= version )) || continue
        query+=" UNION ALL SELECT $i WHERE EXISTS (${unsupported[i]})"
    done
    rejected=$(source_sql -c "$query") || return 1
    if [[ -n $rejected ]]; then
        echo "Cannot replay GitCrab state on CE at SQLx ${rejected//$'\n'/,}" >&2
        return 1
    fi
}

# Pin all four identities, including projects with no statistics. Preserve
# numeric values in PostgreSQL until CE's narrower range has been checked.
capture_daily_fetches() {
    local file=$FBASE/fetches.source
    source_sql -v label="$E7_LABEL" >"$file.new" <<'SQL' || return 1
WITH scoped AS (
    SELECT p.id AS uuid,p.api_id,p.namespace_id AS namespace,r.full_path AS path
    FROM public.projects p
    JOIN public.namespaces n ON n.id=p.namespace_id AND n.kind='user'
        AND n.personal_owner=p.owner AND n.full_path=p.owner
    JOIN public.namespace_routes r ON r.project_id=p.id AND r.full_path=p.owner||'/'||p.name
    WHERE p.ready AND p.name IN (:'label'||'-git',:'label'||'-registry',:'label'||'-ci',:'label'||'-ui')
)
SELECT jsonb_build_object(
    'projects',jsonb_agg(s ORDER BY s.uuid),
    'counts',(SELECT coalesce(jsonb_agg(f ORDER BY f.project_id,f.day),'[]'::jsonb)
              FROM public.project_daily_fetches f))
FROM scoped s
HAVING count(*)=4 AND count(DISTINCT uuid)=4 AND count(DISTINCT namespace)=1
   AND (SELECT count(*) FROM public.projects)=4;
SQL
    [[ -s $file.new ]] || { echo 'Unexpected project identity in daily fetch snapshot' >&2; return 1; }
    if [[ $1 == restore ]]; then
        [[ ! -e $file ]] && mv "$file.new" "$file"
    elif [[ $1 != source-only || -e $file ]]; then
        cmp "$file.new" "$file" >&2
    fi
}
