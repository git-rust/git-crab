# shellcheck shell=bash
# The current E7 source has local actors and one issue and one push delivery.
# A missing relation must fail even when it would be absent from source.counts.
check_late_state() {
    local problem
    problem=$(source_sql <<'SQL'
SELECT CASE
 WHEN EXISTS (SELECT FROM public.issue_state_events WHERE source_commit IS NOT NULL)
   THEN '350 imported issue event'
 WHEN EXISTS (SELECT FROM public.ci_pipelines WHERE imported_history OR tag
              OR history_started_at IS NOT NULL OR history_finished_at IS NOT NULL)
   THEN '351 imported pipeline or tag'
 WHEN EXISTS (SELECT FROM public.forge_cutover) THEN '355 active cutover'
 WHEN EXISTS (SELECT FROM public.pending_repository_removals) THEN '357 pending repository removal'
 WHEN EXISTS (SELECT FROM public.gitlab_issue_note_imports)
   OR EXISTS (SELECT FROM public.gitlab_review_note_imports) THEN '361 imported note receipt'
 WHEN EXISTS (SELECT FROM public.issue_design_discussions)
   OR EXISTS (SELECT FROM public.issue_design_notes)
   OR EXISTS (SELECT parent_sha FROM public.issue_design_versions)
   THEN '360-362 design history'
 WHEN EXISTS (SELECT access_level,source_created_at,group_source_created_at FROM public.gitlab_member_imports)
   THEN '363-366 imported grants'
 WHEN EXISTS (SELECT FROM public.members m WHERE NOT isfinite(m.created_at) OR m.created_at IS NULL
              OR NOT EXISTS (SELECT FROM public.projects p JOIN public.accounts a ON a.username=p.owner
                             WHERE p.id=m.project_id AND a.api_id=m.created_by_id))
   THEN '364 unknown grant creator or time'
 WHEN EXISTS (SELECT FROM public.accounts WHERE NOT sign_ins_tracked_from_creation
              OR NOT isfinite(current_sign_in_at) OR NOT isfinite(last_sign_in_at)
              OR (current_sign_in_at IS NULL)<>(last_sign_in_at IS NULL)
              OR last_sign_in_at>current_sign_in_at OR NOT isfinite(account_confirmed_at)
              OR NOT isfinite(last_activity_on) OR color_scheme_id IS NULL)
   OR (SELECT default_syntax_highlighting_theme FROM public.instance_settings) IS DISTINCT FROM 1
   THEN '369-378 incomplete account history or custom instance theme'
 WHEN EXISTS (SELECT imported_discussion_id FROM public.issue_notes)
   OR EXISTS (SELECT FROM public.review_comments WHERE imported_discussion_id IS NOT NULL)
   THEN '370-374 unmapped discussion'
 WHEN EXISTS (SELECT projects_sort FROM public.user_preferences) THEN '376-383 user preferences'
 WHEN EXISTS (SELECT FROM public.reviews WHERE description IS NULL OR description_is_null IS NULL
              OR (description_is_null AND description<>'')) THEN '377 inconsistent review description'
 WHEN EXISTS (SELECT FROM public.gitlab_review_closures) THEN '381 imported closure'
 WHEN EXISTS (SELECT FROM public.issue_review_mentions) THEN '382 issue mention'
 WHEN EXISTS (SELECT FROM public.review_closing_candidates) THEN '384 pending closing link'
 WHEN EXISTS (SELECT FROM public.ci_pipeline_triggers)
   OR EXISTS (SELECT FROM public.ci_pipelines WHERE trigger_id IS NOT NULL OR source='trigger')
   THEN '385 trigger history'
 WHEN EXISTS (SELECT FROM public.namespaces WHERE parent_id IS NOT NULL
              OR shared_runners_enabled IS NOT TRUE OR allow_descendants_override_disabled_shared_runners IS NOT FALSE)
   THEN '386 group runner policy'
 WHEN EXISTS (SELECT FROM public.projects p WHERE p.shared_runners_enabled IS NOT TRUE
              OR NOT EXISTS (SELECT FROM public.namespaces n WHERE n.id=p.namespace_id AND n.kind='user'
                             AND n.personal_owner=p.owner AND n.full_path=p.owner))
   THEN '387 project runner policy or parent'
END;
SQL
    ) || return 1
    [[ -z $problem ]] || { echo "Cannot replay SQLx $problem" >&2; return 1; }
    check_completed_delivery
}

check_current_state() {
    local problem
    problem=$(source_sql <<'SQL'
SELECT CASE
 WHEN EXISTS (SELECT FROM public.projects WHERE remove_source_branch_after_merge IS NOT TRUE)
   THEN '388 remove_source_branch_after_merge'
 WHEN EXISTS (SELECT FROM public.namespaces WHERE request_access_enabled IS NOT TRUE)
   OR EXISTS (SELECT FROM public.projects WHERE request_access_enabled IS NOT TRUE)
   THEN '389 request_access_enabled'
 WHEN EXISTS (SELECT FROM public.membership_requests) THEN '389 pending membership request'
 WHEN EXISTS (SELECT FROM public.accounts WHERE isfinite(created_at) IS NOT TRUE
              OR isfinite(updated_at) IS NOT TRUE OR updated_at<created_at)
   THEN '390 invalid account updated_at'
 WHEN EXISTS (SELECT FROM public.project_repository_health) THEN '391 repository health'
 WHEN EXISTS (SELECT FROM public.projects WHERE skip_branch_pipelines_for_mrs IS NOT FALSE)
   THEN '392 skip_branch_pipelines_for_mrs'
 WHEN EXISTS (SELECT FROM public.projects WHERE group_runners_enabled IS NOT TRUE)
   THEN '392 group_runners_enabled'
 WHEN EXISTS (SELECT FROM public.ci_jobs WHERE services IS DISTINCT FROM '[]'::jsonb)
   THEN '394 CI job services'
 WHEN EXISTS (SELECT FROM public.ci_jobs WHERE retry_remaining IS DISTINCT FROM 0)
   THEN '395 CI job retry_remaining'
 ELSE 'ok'
END;
SQL
    ) || return 1
    [[ $problem == ok ]] || { echo "Cannot replay SQLx ${problem:-395 missing state check}" >&2; return 1; }
}

# The temporary push hook is deleted after delivery. Its journal disappears
# with the hook, while the independent queue claim and receiver digest remain.
check_completed_delivery() {
    local receipt journal result
    receipt=$(jq -ces '
        select(length==1) | .[0] | select(type=="array" and length==2 and
            map(.object_kind)==["issue_hooks","push_hooks"] and
            (map(.source_id)|unique|length)==2 and .[0].commit_sha==null and
            (.[1].commit_sha|test("^[0-9a-f]{40}$")) and .[1].journal_sha256==null and
            (.[0].journal_sha256|test("^[0-9a-f]{64}$")) and
            all(.[]; (.source_id|test("^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")) and
                (.payload_sha256|test("^[0-9a-f]{64}$")) and
                ([.project_id,.object_id]|all(type=="number" and .>0 and .==floor and .<=9007199254740991))))' \
        "$CHECKPOINT/forge-deliveries.json") || { echo 'Missing or invalid SQLx 356 delivery proof' >&2; return 1; }
    journal=$(source_sql -c 'SELECT request_data FROM public.project_webhook_events' |
        jq -ceS 'objects' | sha256sum) || return 1
    [[ ${journal%% *} == "$(jq -er '.[0].journal_sha256' <<<"$receipt")" ]] || {
        echo 'Cannot reconcile SQLx 356 issue journal' >&2
        return 1
    }
    result=$(source_sql -v receipt="$receipt" -v label="$E7_LABEL" <<'SQL'
WITH verified AS (
    SELECT d.object_kind,d.object_id,d.source_id,p.id AS project_id,p.name,d.queue_id
    FROM jsonb_to_recordset(:'receipt'::jsonb) r(object_id bigint,project_id bigint,source_id text,
                                              object_kind text,payload_sha256 text)
    JOIN public.delivery_effects d USING (object_kind,object_id,source_id)
    JOIN public.projects p ON p.api_id=r.project_id
    WHERE d.destination='project_hook' AND d.queue_id>0 AND d.part=0
      AND d.state='delivered' AND d.receipt='200' AND d.payload_sha256=decode(r.payload_sha256,'hex')
      AND d.reply_digest IS NULL AND d.unsubscribe_digest IS NULL
      AND (d.object_kind='issue_hooks' OR (d.object_id=p.api_id AND p.name=:'label'||'-ci'))
)
SELECT (SELECT count(*) FROM public.delivery_effects)=2
   AND (SELECT count(DISTINCT queue_id) FROM verified)=2
   AND (SELECT count(*) FROM verified WHERE object_kind='push_hooks')=1
   AND (SELECT count(*) FROM public.project_webhook_events)=1
   AND NOT EXISTS (SELECT FROM public.pipeline_webhook_deliveries)
   AND EXISTS (
       SELECT FROM verified v JOIN public.project_webhook_events e
           ON e.request_headers->>'Idempotency-Key'=v.source_id AND e.trigger=v.object_kind
       JOIN public.project_webhooks h ON h.id=e.hook_id AND h.project_id=v.project_id
       JOIN public.issues i ON i.id=v.object_id AND i.project_id=h.project_id
       WHERE v.name=:'label'||'-git' AND e.trigger='issue_hooks' AND e.response_status='200'
         AND v.source_id=e.request_headers->>'webhook-id'
         AND e.request_data#>'{object_attributes,id}'=to_jsonb(i.id)
         AND e.request_data#>>'{object_attributes,title}'=i.title);
SQL
    ) || return 1
    [[ $result == t ]] || { echo 'Cannot reconcile SQLx 356 delivery receipt' >&2; return 1; }
}
