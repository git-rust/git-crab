    SELECT project_id FROM push_events WHERE actor=$1
    UNION SELECT project_id FROM forge_issues WHERE author=$1 AND forge_issues_available(project_id,$1)
    UNION SELECT project_id FROM reviews WHERE author=$1 AND forge_merge_requests_available(project_id,$1)
    UNION SELECT i.project_id FROM issue_notes n JOIN forge_issues i ON i.id=n.issue_id
        WHERE n.author=$1 AND (NOT n.internal OR forge_can_read_internal_issue_notes($1,i.project_id))
          AND EXISTS(SELECT FROM forge_readable_issues($1,i.project_id) v WHERE v.id=i.id)
    UNION SELECT r.project_id FROM review_comments n JOIN reviews r ON r.id=n.review_id
        WHERE n.author=$1 AND forge_merge_requests_available(r.project_id,$1)
