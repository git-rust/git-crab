-- GitLab keeps the temporary merge-head diff (type 2) outside the user-visible version list.
SELECT to_jsonb(m) || jsonb_build_object('created_at',m.created_at AT TIME ZONE 'UTC',
    'updated_at',m.updated_at AT TIME ZONE 'UTC','state',CASE m.state_id WHEN 1 THEN 'opened' END,
    'merge_params',json_build_object('force_remove_source_branch',m.merge_params = E'---\nforce_remove_source_branch: true\n'),
    'source_branch_sha',d.head_commit_sha,'target_branch_sha',d.start_commit_sha,
    'inline_diff_ids', ARRAY(SELECT v.id FROM merge_request_diffs v
        WHERE v.merge_request_id=m.id AND v.diff_type=1 ORDER BY v.id),
    'inline_diffs', (SELECT jsonb_agg(jsonb_build_object(
        'id',v.id,'project_id',v.project_id,'merge_request_id',v.merge_request_id,
        'diff_type',v.diff_type,'state',v.state,'created_at',v.created_at AT TIME ZONE 'UTC',
        'base_commit_sha',v.base_commit_sha,'start_commit_sha',v.start_commit_sha,'head_commit_sha',v.head_commit_sha,
        'patch_id_sha',encode(v.patch_id_sha,'hex'),'real_size',v.real_size,
        'stored_externally',coalesce(v.stored_externally,false),'files_count',v.files_count,'commits_count',v.commits_count,
        'files',(SELECT jsonb_agg(jsonb_build_object(
            'old_path',f.old_path,'new_path',coalesce(f.new_path,f.old_path),'a_mode',f.a_mode,'b_mode',f.b_mode,
            'new_file',f.new_file,'renamed_file',f.renamed_file,'deleted_file',f.deleted_file,
            'generated_file',f.generated,'too_large',f.too_large,'collapsed',false,
            'diff',CASE WHEN NOT f.binary AND NOT f.encoded_file_path AND f.external_diff_offset IS NULL
                AND f.external_diff_size IS NULL AND f.project_id=v.project_id THEN f.diff END) ORDER BY f.relative_order)
            FROM merge_request_diff_files f WHERE f.merge_request_diff_id=v.id),
        'commits',(SELECT jsonb_agg(encode(cm.sha,'hex') ORDER BY c.relative_order)
            FROM merge_request_diff_commits c LEFT JOIN merge_request_commits_metadata cm
                ON cm.id=c.merge_request_commits_metadata_id AND cm.project_id=c.project_id
            WHERE c.merge_request_diff_id=v.id AND c.project_id=v.project_id)) ORDER BY v.id)
        FROM merge_request_diffs v WHERE v.merge_request_id=m.id AND v.diff_type IS DISTINCT FROM 2),
    'notes', (SELECT jsonb_agg(to_jsonb(n) || jsonb_build_object('created_at',n.created_at AT TIME ZONE 'UTC',
        'updated_at',n.updated_at AT TIME ZONE 'UTC') ORDER BY n.id)
        FROM notes n WHERE n.project_id=m.target_project_id AND n.noteable_id=m.id
        AND n.noteable_type='MergeRequest' AND NOT n.system))
    FROM merge_requests m LEFT JOIN merge_request_diffs d ON d.id=m.latest_merge_request_diff_id AND d.merge_request_id=m.id AND d.diff_type=1
    WHERE m.target_project_id=:'project_id'
    ORDER BY m.id;
