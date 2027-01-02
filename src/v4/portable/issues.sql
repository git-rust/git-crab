SELECT jsonb_build_object(
    'id',i.id,'iid',i.iid,'project_id',p.api_id,'title',i.title,
    'imported_from',i.imported_from,
    'description',CASE WHEN NOT i.description_is_null THEN i.description END,
    'state',CASE WHEN i.is_closed THEN 'closed' ELSE 'opened' END,
    'author_id',i.author_id,'created_at',i.created_at,'updated_at',i.updated_at,
    'closed_at',i.closed_at,'closed_by_id',i.closer_id,'due_date',i.due_date,
    'confidential',i.confidential,'discussion_locked',i.discussion_locked,
    'issue_type',i.issue_type,'work_item_type',jsonb_build_object('name',initcap(i.issue_type)),
    'milestone',CASE WHEN NOT ('milestones'=ANY($2)) AND i.milestone->>'project_id'=p.api_id::text THEN i.milestone END,
    'issue_assignees',CASE WHEN i.assignee_id IS NULL THEN '[]'::jsonb
        ELSE jsonb_build_array(jsonb_build_object('user_id',i.assignee_id)) END,
    'label_links',ARRAY(
        SELECT jsonb_build_object('label',jsonb_build_object('id',l.id,'project_id',p.api_id,
            'type','ProjectLabel','title',l.name,'color',l.color,'description',l.description))
        FROM issue_labels x JOIN project_labels l ON l.id=x.label_id AND l.project_id=x.project_id
        WHERE x.project_id=p.id AND x.issue_iid=i.iid AND NOT ('labels'=ANY($2)) ORDER BY l.id),
    'notes',ARRAY(
        SELECT jsonb_build_object('id',n.id,'project_id',p.api_id,'noteable_type','Issue','noteable_id',i.id,
            'author_id',a.api_id,'created_at',n.created_at,'updated_at',n.updated_at,
            'system',false,'internal',n.internal,'note',n.body,'discussion_id',coalesce(n.thread_id,n.imported_discussion_id),
            'resolved_at',n.resolved_at,'resolved_by_id',resolver.api_id,
            'type',CASE WHEN n.thread_id IS NOT NULL THEN 'DiscussionNote' END)
        FROM issue_notes n JOIN accounts a ON a.username=n.author
        LEFT JOIN accounts resolver ON resolver.username=n.resolved_by
        WHERE n.issue_id=i.id ORDER BY n.id),
    'resource_state_events',ARRAY(
        SELECT jsonb_build_object('id',e.id,'issue_id',i.id,'user_id',a.api_id,'state',e.state,
            'created_at',e.created_at,'source_commit',e.source_commit,'source_merge_request_id',NULL,
            'close_after_error_tracking_resolve',false,'close_auto_resolve_prometheus_alert',false)
        FROM issue_state_events e JOIN accounts a ON a.username=e.author
        WHERE e.issue_id=i.id ORDER BY e.gitlab_source_id NULLS LAST,e.id),
    'zoom_meetings',ARRAY(
        SELECT jsonb_build_object('project_id',p.api_id,'issue_status','added','url',m.url)
        FROM issue_zoom_meetings m WHERE m.issue_id=i.id),
    'designs',ARRAY(
        SELECT jsonb_build_object('iid',d.iid,'project_id',p.api_id,'filename',d.filename,
            'relative_position',d.relative_position,'notes',ARRAY(
                SELECT jsonb_build_object(
                    'id',n.id,'project_id',p.api_id,'type','DiffNote','noteable_type','DesignManagement::Design',
                    'note',n.body,'author_id',author.api_id,'author',jsonb_build_object('name',coalesce(author.display_name,author.username)),
                    'created_at',n.created_at,'updated_at',n.updated_at,'last_edited_at',n.last_edited_at,
                    'updated_by_id',editor.api_id,'system',false,'confidential',false,'events','[]'::jsonb,
                    'resolved_at',t.resolved_at,'resolved_by_id',resolver.api_id,'resolved_by_push',false,
                    'discussion_id',coalesce(t.source_thread,substr(encode(sha256(uuid_send(t.id)),'hex'),1,40)),
                    'position',anchor.refs || jsonb_build_object('x',t.x,'y',t.y,'width',t.width,'height',t.height),
                    'original_position',anchor.refs || jsonb_build_object('x',t.original_x,'y',t.original_y,
                        'width',t.original_width,'height',t.original_height))
                FROM issue_design_discussions t JOIN issue_design_notes n ON n.discussion_id=t.id
                JOIN issue_design_versions v ON v.id=t.version_id
                JOIN accounts author ON author.username=n.author
                LEFT JOIN accounts editor ON editor.username=n.editor
                LEFT JOIN accounts resolver ON resolver.username=t.resolved_by
                CROSS JOIN LATERAL (SELECT 'designs/issue-'||i.iid||'/'||d.filename AS path) image
                CROSS JOIN LATERAL (SELECT jsonb_build_object(
                    'base_sha',v.parent_sha,'start_sha',v.parent_sha,'head_sha',v.sha,
                    'position_type','image','old_path',CASE WHEN t.had_old_path THEN image.path END,
                    'new_path',image.path) AS refs) anchor
                WHERE t.design_id=d.id ORDER BY n.id))
        FROM issue_designs d WHERE d.issue_id=i.id ORDER BY d.id),
    'design_versions',ARRAY(
        SELECT jsonb_build_object('created_at',v.created_at,'sha',v.sha,'author_id',a.api_id,
            'namespace_id',p.namespace_id,'actions',ARRAY(
                SELECT jsonb_build_object('event',e.event,'design',jsonb_build_object(
                    'iid',d.iid,'project_id',p.api_id,'filename',d.filename,'relative_position',d.relative_position))
                FROM issue_design_actions e JOIN issue_designs d ON d.id=e.design_id
                WHERE e.version_id=v.id ORDER BY d.id))
        FROM issue_design_versions v JOIN accounts a ON a.username=v.author
        WHERE v.issue_id=i.id ORDER BY v.id))
FROM issue_details i JOIN forge_projects p ON p.id=i.project_id
WHERE p.id=$1 ORDER BY i.iid
